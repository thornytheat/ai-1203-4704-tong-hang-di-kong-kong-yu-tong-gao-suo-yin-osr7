"""Low-altitude general aviation NOTAM incremental index and rollback package."""

from .runtime_cfg import NotamRuntimeConfig, resolve_runtime_config

__all__ = [
    "NotamRuntimeConfig",
    "resolve_runtime_config",
]
__version__ = "0.1.0"
