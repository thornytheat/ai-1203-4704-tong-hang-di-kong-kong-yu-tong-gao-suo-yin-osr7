"""Corridor NOTAM searcher with stable LogSumExp/Softmax (TRAP-31), RRF fusion (TRAP-50), and empty-set safety (TRAP-43)."""

from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

from ..delta_segment_builder.contracts import CompiledIndexSegment
from ..window_validity_eval.contracts import FlightCorridorQuery, WindowOverlapMatch
from .contracts import (
    CorridorSearchMetrics,
    CorridorSearchResult,
    EvidenceNotamEntry,
    RankedNotamHit,
    SegmentVerdict,
    SegmentedCorridorResult,
)


def logsumexp_stable(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) subtracting max(x) to avoid overflow/underflow (TRAP-31)."""
    if not values:
        return float("-inf")
    peak = max(values)
    if math.isinf(peak):
        return peak
    acc = sum(math.exp(val - peak) for val in values)
    return peak + math.log(acc)


def softmax_stable(values: Sequence[float]) -> tuple[float, ...]:
    """Numerically stable softmax returning valid probability simplex even at +-500 logits (TRAP-31)."""
    if not values:
        return ()
    lse = logsumexp_stable(values)
    probs = [math.exp(val - lse) for val in values]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(values)
        return tuple(uniform for _ in values)
    return tuple(p / total for p in probs)


def evaluate_retrieval_metrics_safe(
    ranked_ids: Sequence[str],
    relevant_ids: set[str],
    k: int = 5,
) -> CorridorSearchMetrics:
    """Compute Precision/Recall/PR-AUC/F1 safely when relevant set or hit set is empty (TRAP-43)."""
    cutoff = max(1, int(k))
    top_slice = list(ranked_ids[:cutoff])

    if not relevant_ids and not top_slice:
        return CorridorSearchMetrics(
            status_code="EMPTY_GROUND_TRUTH_AND_EMPTY_HITS",
            empty_query_count=1,
            precision_at_k=None,
            recall_at_k=None,
            pr_auc=None,
            f1_score=None,
            logsumexp_partition=0.0,
        )
    if not relevant_ids:
        return CorridorSearchMetrics(
            status_code="NO_POSITIVE_LABELS",
            empty_query_count=1,
            precision_at_k=0.0,
            recall_at_k=None,
            pr_auc=None,
            f1_score=0.0,
            logsumexp_partition=0.0,
        )
    if not top_slice:
        return CorridorSearchMetrics(
            status_code="EMPTY_RESULT",
            empty_query_count=1,
            precision_at_k=0.0,
            recall_at_k=0.0,
            pr_auc=0.0,
            f1_score=0.0,
            logsumexp_partition=0.0,
        )

    tp = 0
    precisions_at_hits: list[float] = []
    for idx, doc_id in enumerate(top_slice, start=1):
        if doc_id in relevant_ids:
            tp += 1
            precisions_at_hits.append(tp / idx)

    precision = tp / len(top_slice)
    recall = tp / len(relevant_ids)
    pr_auc = sum(precisions_at_hits) / len(relevant_ids)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0
    return CorridorSearchMetrics(
        status_code="EVALUATED_OK",
        empty_query_count=0,
        precision_at_k=precision,
        recall_at_k=recall,
        pr_auc=pr_auc,
        f1_score=f1,
        logsumexp_partition=0.0,
    )


def _tie_safe_ranks_and_quantiles(entries: list[tuple[str, float]]) -> tuple[dict[str, int], dict[str, float]]:
    """Map raw channel scores into tie-aware ranks and scale-invariant [0, 1] quantiles (TRAP-50)."""
    if not entries:
        return {}, {}
    ordered = sorted(entries, key=lambda pair: (-pair[1], pair[0]))
    count = len(ordered)
    rank_out: dict[str, int] = {}
    quant_out: dict[str, float] = {}
    cursor = 0
    while cursor < count:
        end = cursor + 1
        while end < count and math.isclose(ordered[end][1], ordered[cursor][1], rel_tol=1e-12, abs_tol=1e-12):
            end += 1
        rank_val = cursor + 1
        if ordered[cursor][1] <= 0.0:
            q_val = 0.0
        elif count == 1:
            q_val = 1.0
        else:
            q_val = 1.0 - (cursor / (count - 1))
        for pos in range(cursor, end):
            key = ordered[pos][0]
            rank_out[key] = rank_val
            quant_out[key] = q_val
        cursor = end
    return rank_out, quant_out


class CorridorSearcher:
    """Multi-channel low-altitude corridor NOTAM retriever with stable softmax and RRF fusion."""

    def __init__(
        self,
        airspace_cfg: dict[str, Any] | None = None,
        ranking_cfg: dict[str, Any] | None = None,
    ) -> None:
        grid_cfg = airspace_cfg or {}
        rank_cfg = ranking_cfg or {}
        self._neighbors: dict[str, set[str]] = {
            str(k).upper(): {str(n).upper() for n in vals}
            for k, vals in (grid_cfg.get("grid_neighbors") or {}).items()
        }
        self._severity_weights: dict[str, float] = {
            str(k).upper(): float(v)
            for k, v in (grid_cfg.get("severity_weights") or {}).items()
        }
        mix = rank_cfg.get("channel_mix") or {}
        self._w_grid = float(mix.get("grid_proximity", 0.44))
        self._w_term = float(mix.get("term_relevance", 0.31))
        self._w_alt = float(mix.get("altitude_overlap", 0.25))
        self._rrf_k = float(rank_cfg.get("fusion_rrf_k", 32.0))
        self._softmax_scale = float(rank_cfg.get("softmax_scale", 3.2))
        self._exposure_decay = float(rank_cfg.get("exposure_decay", 0.88))

    def _grid_proximity_score(self, query_grids: tuple[str, ...], notam_grids: Iterable[str]) -> float:
        q_set = set(query_grids)
        n_set = {str(g).upper() for g in notam_grids}
        if not q_set or not n_set:
            return 0.0
        direct_hits = len(q_set & n_set)
        if direct_hits > 0:
            return 1.0 + 0.15 * min(3, direct_hits - 1)
        neighbor_hits = 0
        for qg in q_set:
            if self._neighbors.get(qg, set()) & n_set:
                neighbor_hits += 1
        return (0.42 * (neighbor_hits / len(q_set))) if neighbor_hits > 0 else 0.0

    def _term_relevance_score(
        self,
        query_keywords: tuple[str, ...],
        notam_tokens: Iterable[str],
        segment: CompiledIndexSegment,
    ) -> float:
        if not query_keywords:
            return 0.0
        doc_tokens = {str(t).lower() for t in notam_tokens}
        total_docs = max(1, len(segment.records_by_id))
        score = 0.0
        for kw in query_keywords:
            low = kw.lower()
            if low in doc_tokens:
                df = len(segment.term_postings.get(low, ()))
                idf = math.log(1.0 + (total_docs + 0.5) / (df + 0.5))
                score += 6.0 * idf
        return score

    def _exposure_debias(self, slot_rank: int) -> float:
        clamped = max(1, min(16, int(slot_rank)))
        prop = self._exposure_decay ** (clamped - 1)
        return 1.0 + 0.12 * math.log(1.0 / max(0.30, prop))

    def search_corridor(
        self,
        segment: CompiledIndexSegment,
        query: FlightCorridorQuery,
        window_matches: Sequence[WindowOverlapMatch],
        channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0),
        apply_exposure_debias: bool = True,
    ) -> CorridorSearchResult:
        """Fuse grid, term, and altitude channels via RRF/quantile (TRAP-50) & stable softmax (TRAP-31)."""
        if not window_matches:
            return CorridorSearchResult(
                flight_plan_id=query.flight_plan_id,
                epoch_id=segment.epoch_id,
                cache_signature=segment.cache_signature,
                status_code="EMPTY_RESULT",
                hits=(),
                logsumexp_z=0.0,
                diagnostics=("NO_TEMPORALLY_ACTIVE_NOTAM",),
            )

        scale_g, scale_t, scale_a = channel_scales
        raw_rows: list[tuple[WindowOverlapMatch, float, float, float]] = []
        for match in window_matches:
            rec = match.record
            grid_s = self._grid_proximity_score(query.corridor_grids, rec.get("grid_cells", [])) * scale_g
            term_s = self._term_relevance_score(query.keywords, rec.get("tokens", []), segment) * scale_t
            alt_s = match.altitude_overlap_ratio * scale_a
            if grid_s <= 0.0 and term_s <= 0.0:
                continue
            raw_rows.append((match, grid_s, term_s, alt_s))

        if not raw_rows:
            return CorridorSearchResult(
                flight_plan_id=query.flight_plan_id,
                epoch_id=segment.epoch_id,
                cache_signature=segment.cache_signature,
                status_code="EMPTY_RESULT",
                hits=(),
                logsumexp_z=0.0,
                diagnostics=("NO_SPATIAL_OR_LEXICAL_CORRIDOR_HIT",),
            )

        g_ranks, g_quants = _tie_safe_ranks_and_quantiles([(m.notam_id, gs) for m, gs, _, _ in raw_rows])
        t_ranks, t_quants = _tie_safe_ranks_and_quantiles([(m.notam_id, ts) for m, _, ts, _ in raw_rows])
        a_ranks, a_quants = _tie_safe_ranks_and_quantiles([(m.notam_id, als) for m, _, _, als in raw_rows])

        w_norm = self._w_grid + self._w_term + self._w_alt
        wg, wt, wa = self._w_grid / w_norm, self._w_term / w_norm, self._w_alt / w_norm

        fused_items: list[tuple[float, float, WindowOverlapMatch, float, float, float]] = []
        for match, gs, ts, als in raw_rows:
            nid = match.notam_id
            rrf_g = (1.0 / (self._rrf_k + g_ranks[nid])) if gs > 0.0 else 0.0
            rrf_t = (1.0 / (self._rrf_k + t_ranks[nid])) if ts > 0.0 else 0.0
            rrf_a = (1.0 / (self._rrf_k + a_ranks[nid])) if als > 0.0 else 0.0
            rrf_mix = (wg * rrf_g + wt * rrf_t + wa * rrf_a) * (self._rrf_k + 1.0)
            quant_mix = wg * g_quants[nid] + wt * t_quants[nid] + wa * a_quants[nid]

            severity = self._severity_weights.get(str(match.record.get("restriction_type", "")).upper(), 0.5)
            debias = self._exposure_debias(int(match.record.get("slot_rank", 1))) if apply_exposure_debias else 1.0
            fused = (0.58 * rrf_mix + 0.42 * quant_mix) * (0.75 + 0.25 * severity) * debias
            logit = self._softmax_scale * (fused + 0.35 * match.overlap_ratio)
            fused_items.append((fused, logit, match, gs, ts, als))

        fused_items.sort(key=lambda entry: (-entry[0], entry[2].notam_id))
        top_items = fused_items[: max(1, query.top_n)]

        logits = [entry[1] for entry in top_items]
        lse_z = logsumexp_stable(logits)
        probs = softmax_stable(logits)

        ranked_hits: list[RankedNotamHit] = []
        for idx, (entry, prob) in enumerate(zip(top_items, probs), start=1):
            fused, logit, match, gs, ts, als = entry
            rec = match.record
            ranked_hits.append(
                RankedNotamHit(
                    rank=idx,
                    notam_id=match.notam_id,
                    restriction_type=str(rec["restriction_type"]),
                    grid_cells=tuple(str(c) for c in rec.get("grid_cells", [])),
                    lower_m=int(rec["lower_m"]),
                    upper_m=int(rec["upper_m"]),
                    effective_utc=str(rec["effective_utc"]),
                    expiry_utc=str(rec["expiry_utc"]),
                    summary=str(rec["summary"]),
                    grid_proximity_raw=gs,
                    term_relevance_raw=ts,
                    altitude_overlap_raw=als,
                    fused_rank_score=fused,
                    urgency_logit=logit,
                    urgency_probability=prob,
                    overlap_seconds=match.overlap_seconds,
                )
            )

        return CorridorSearchResult(
            flight_plan_id=query.flight_plan_id,
            epoch_id=segment.epoch_id,
            cache_signature=segment.cache_signature,
            status_code="OK",
            hits=tuple(ranked_hits),
            logsumexp_z=lse_z,
            diagnostics=(),
        )

    def select_segment_evidence(
        self,
        query: FlightCorridorQuery,
        per_segment_results: Sequence[tuple[str, CorridorSearchResult]],
        evidence_budget: int,
    ) -> SegmentedCorridorResult:
        """Decide which NOTAMs enter the receipt under the duty desk's check budget.

        Every NO_FLY leg must receive at least one listed evidence NOTAM before
        remaining budget is spent on global relevance. NOTAMs shared across legs
        cover all of them with a single budget slot. When the budget cannot list
        evidence for every NO_FLY leg, the uncovered legs are flagged in
        ``segments_missing_evidence`` and the status becomes EVIDENCE_INCOMPLETE —
        never EMPTY_RESULT — so an under-listed receipt is never read as "no restriction".
        """
        budget = max(0, int(evidence_budget))
        epoch_id = per_segment_results[0][1].epoch_id if per_segment_results else 0
        cache_signature = per_segment_results[0][1].cache_signature if per_segment_results else ""

        candidates: dict[str, dict[str, Any]] = {}
        for seg_id, res in per_segment_results:
            for hit in res.hits:
                entry = candidates.get(hit.notam_id)
                if entry is None:
                    entry = {"covers": set(), "best_fused": float("-inf"), "best_hit": None}
                    candidates[hit.notam_id] = entry
                entry["covers"].add(seg_id)
                if hit.fused_rank_score > entry["best_fused"]:
                    entry["best_fused"] = hit.fused_rank_score
                    entry["best_hit"] = hit

        uncovered = {seg_id for seg_id, res in per_segment_results if res.hits}
        selected: list[str] = []
        selected_set: set[str] = set()
        reasons: dict[str, str] = {}

        # Phase 1: greedy set cover — each pick maximizes newly covered NO_FLY legs.
        while uncovered and len(selected) < budget:
            best_nid = ""
            best_key: tuple[int, float] = (0, float("-inf"))
            for nid in sorted(candidates):
                if nid in selected_set:
                    continue
                new_covers = len(candidates[nid]["covers"] & uncovered)
                key = (new_covers, candidates[nid]["best_fused"])
                if new_covers > 0 and key > best_key:
                    best_key = key
                    best_nid = nid
            if not best_nid:
                break
            selected.append(best_nid)
            selected_set.add(best_nid)
            reasons[best_nid] = "SEGMENT_COVERAGE"
            uncovered -= candidates[best_nid]["covers"]

        # Phase 2: spend leftover budget on the most urgent remaining NOTAMs.
        if len(selected) < budget:
            remaining = [nid for nid in candidates if nid not in selected_set]
            remaining.sort(key=lambda nid: (-candidates[nid]["best_fused"], nid))
            for nid in remaining[: budget - len(selected)]:
                selected.append(nid)
                selected_set.add(nid)
                reasons[nid] = "RELEVANCE_FILL"

        missing = tuple(sorted(uncovered))
        evidence_hits = tuple(
            EvidenceNotamEntry(
                rank=idx,
                notam_id=nid,
                covers_segments=tuple(sorted(candidates[nid]["covers"])),
                selection_reason=reasons[nid],
                hit=candidates[nid]["best_hit"],
            )
            for idx, nid in enumerate(selected, start=1)
        )

        verdicts = tuple(
            SegmentVerdict(
                segment_id=seg_id,
                verdict="NO_FLY" if res.hits else "CLEAR",
                candidate_count=len(res.hits),
                evidence_notam_ids=tuple(
                    nid for nid in selected if seg_id in candidates[nid]["covers"]
                ),
                diagnostics=res.diagnostics,
            )
            for seg_id, res in per_segment_results
        )

        if not any(res.hits for _, res in per_segment_results):
            status_code = "EMPTY_RESULT"
            merged: list[str] = []
            for _, res in per_segment_results:
                for diag in res.diagnostics:
                    if diag not in merged:
                        merged.append(diag)
            diagnostics = tuple(merged) or ("NO_TEMPORALLY_ACTIVE_NOTAM",)
        elif missing:
            status_code = "EVIDENCE_INCOMPLETE"
            diagnostics = ("EVIDENCE_BUDGET_EXHAUSTED",)
        else:
            status_code = "OK"
            diagnostics = ()

        lse_z = logsumexp_stable(
            [candidates[nid]["best_hit"].urgency_logit for nid in selected]
        )
        if not selected:
            lse_z = 0.0

        return SegmentedCorridorResult(
            flight_plan_id=query.flight_plan_id,
            epoch_id=epoch_id,
            cache_signature=cache_signature,
            status_code=status_code,
            segment_verdicts=verdicts,
            segments_missing_evidence=missing,
            evidence_budget=budget,
            hits=evidence_hits,
            logsumexp_z=lse_z,
            diagnostics=diagnostics,
        )
