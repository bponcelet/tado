"""Application configuration, loaded from an optional JSON file."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields
from pathlib import Path


@dataclass
class Config:
    data_dir: Path = Path("data")
    host: str = "127.0.0.1"
    port: int = 8765
    # Live readings: one zoneStates call covers every room.
    poll_interval_minutes: int = 30
    # How many past days of 15-minute history to fetch per room (dayReport).
    backfill_days: int = 30
    # Fallback daily quota when the API has not reported one yet (free tier: 100/day).
    daily_request_limit: int = 100
    # Requests kept aside so history backfill never starves live polling.
    request_reserve: int = 10
    # Only needed if the tado account has several homes.
    home_id: int | None = None
    # Relative humidity thresholds (%).
    humidity_dry: float = 30.0
    humidity_elevated: float = 60.0
    humidity_high: float = 70.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "climate.db"

    @property
    def token_path(self) -> Path:
        return self.data_dir / "tokens.json"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "tado-monitor.log"

    @property
    def live_calls_per_day(self) -> int:
        return math.ceil(24 * 60 / self.poll_interval_minutes)


def load_config(path: Path) -> Config:
    """Load the config file if it exists; missing keys keep their defaults."""
    raw: dict = {}
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown config keys in {path}: {', '.join(sorted(unknown))}")

    cfg = Config(**raw)
    data_dir = Path(cfg.data_dir)
    if not data_dir.is_absolute():
        data_dir = path.resolve().parent / data_dir
    cfg.data_dir = data_dir

    if cfg.poll_interval_minutes < 5:
        raise ValueError("poll_interval_minutes must be at least 5")
    if cfg.backfill_days < 0:
        raise ValueError("backfill_days must be >= 0")
    if not cfg.humidity_dry < cfg.humidity_elevated < cfg.humidity_high:
        raise ValueError("Expected humidity_dry < humidity_elevated < humidity_high")
    return cfg
