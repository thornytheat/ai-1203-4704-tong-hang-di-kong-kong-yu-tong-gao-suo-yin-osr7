"""M5: Multi-channel corridor searcher with stable LogSumExp/Softmax, RRF fusion, and empty-set safety."""

from .contracts import (
    CorridorSearchMetrics,
    CorridorSearchResult,
    EvidenceNotamEntry,
    RankedNotamHit,
    SegmentVerdict,
    SegmentedCorridorResult,
)
from .service import (
    CorridorSearcher,
    evaluate_retrieval_metrics_safe,
    logsumexp_stable,
    softmax_stable,
)

__all__ = [
    "CorridorSearchMetrics",
    "CorridorSearchResult",
    "CorridorSearcher",
    "EvidenceNotamEntry",
    "RankedNotamHit",
    "SegmentVerdict",
    "SegmentedCorridorResult",
    "evaluate_retrieval_metrics_safe",
    "logsumexp_stable",
    "softmax_stable",
]
