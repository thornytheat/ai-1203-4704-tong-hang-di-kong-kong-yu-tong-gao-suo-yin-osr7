"""M4: Atomic epoch switching and non-destructive batch cancellation rollback controller."""

from .contracts import (
    EpochIntegrityReport,
    RollbackExecutionReport,
    RollbackTargetError,
)
from .service import EpochRollbackController

__all__ = [
    "EpochIntegrityReport",
    "EpochRollbackController",
    "RollbackExecutionReport",
    "RollbackTargetError",
]
