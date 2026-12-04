"""Configuration loader and fingerprint builder for airline_notam_index."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, NamedTuple


class NotamRuntimeConfig(NamedTuple):
    """Resolved runtime parameters loaded from configs and environment overrides."""

    bind_addr: str
    listen_port: int
    state_dir: Path
    ledger_db: Path
    cfg_root: Path
    fixtures_dir: Path
    airspace_grid: dict[str, Any]
    ranking_weights: dict[str, Any]

    def fingerprint(self) -> str:
        """Compute deterministic SHA-256 fingerprint across grid and ranking settings."""
        blob = json.dumps(
            {
                "airspace_grid": self.airspace_grid,
                "ranking_weights": self.ranking_weights,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _read_config_mapping(file_path: Path) -> dict[str, Any]:
    if not file_path.exists():
        raise FileNotFoundError(f"Missing NOTAM config file: {file_path}")
    loaded = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected JSON object in {file_path}")
    return loaded


def resolve_runtime_config(
    cfg_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    ledger_db: str | Path | None = None,
) -> NotamRuntimeConfig:
    """Resolve runtime directories, port settings, and JSON policy documents."""
    repo_root = Path(__file__).resolve().parents[2]
    resolved_cfg = Path(
        cfg_root or os.environ.get("NOTAM_CFG_ROOT") or (repo_root / "configs")
    ).resolve()
    resolved_state = Path(
        state_dir or os.environ.get("NOTAM_STATE_DIR") or (repo_root / "state")
    ).resolve()
    resolved_db = Path(
        ledger_db or os.environ.get("NOTAM_LEDGER_DB") or (resolved_state / "notam_ledger.db")
    ).resolve()
    fixtures_dir = (repo_root / "sample_data").resolve()

    bind_addr = os.environ.get("NOTAM_BIND_ADDR", "0.0.0.0")
    listen_port = int(os.environ.get("NOTAM_LISTEN_PORT", "18323"))

    grid_cfg = _read_config_mapping(resolved_cfg / "airspace_grid.json")
    rank_cfg = _read_config_mapping(resolved_cfg / "ranking_weights.json")

    return NotamRuntimeConfig(
        bind_addr=bind_addr,
        listen_port=listen_port,
        state_dir=resolved_state,
        ledger_db=resolved_db,
        cfg_root=resolved_cfg,
        fixtures_dir=fixtures_dir,
        airspace_grid=grid_cfg,
        ranking_weights=rank_cfg,
    )
