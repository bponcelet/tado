"""Derived climate metrics."""

from __future__ import annotations

import math

from .config import Config


def dew_point(temperature: float | None, humidity: float | None) -> float | None:
    """Dew point in °C (Magnus formula). Surfaces colder than this collect condensation."""
    if temperature is None or humidity is None or humidity <= 0:
        return None
    a, b = 17.62, 243.12
    gamma = math.log(humidity / 100) + a * temperature / (b + temperature)
    return b * gamma / (a - gamma)


def humidity_status(humidity: float | None, cfg: Config) -> str:
    if humidity is None:
        return "unknown"
    if humidity >= cfg.humidity_high:
        return "high"
    if humidity >= cfg.humidity_elevated:
        return "elevated"
    if humidity < cfg.humidity_dry:
        return "dry"
    return "ok"
