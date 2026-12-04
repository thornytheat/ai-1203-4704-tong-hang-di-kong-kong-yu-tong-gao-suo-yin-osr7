"""M3: Incremental inverted delta segment builder with epoch+config digest cache invalidation."""

from .contracts import (
    CompiledIndexSegment,
    SegmentCacheTelemetry,
    SegmentChainCycleError,
    SegmentDiffReport,
)
from .service import DeltaSegmentBuilder, compute_segment_diff

__all__ = [
    "CompiledIndexSegment",
    "DeltaSegmentBuilder",
    "SegmentCacheTelemetry",
    "SegmentChainCycleError",
    "SegmentDiffReport",
    "compute_segment_diff",
]
