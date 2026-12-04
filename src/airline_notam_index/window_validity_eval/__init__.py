"""M6: Half-open [start, end) validity window evaluator with batch invariance."""

from .contracts import (
    BatchWindowEvaluation,
    FlightCorridorQuery,
    WindowOverlapMatch,
)
from .service import (
    WindowValidityEvaluator,
    evaluate_half_open_overlap,
)

__all__ = [
    "BatchWindowEvaluation",
    "FlightCorridorQuery",
    "WindowOverlapMatch",
    "WindowValidityEvaluator",
    "evaluate_half_open_overlap",
]
