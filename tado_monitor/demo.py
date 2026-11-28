"""Synthetic data so the dashboard can be previewed without a tado account."""

from __future__ import annotations

import math
import random
import time
from datetime import datetime

from .storage import Storage

DEMO_ROOMS = [
    # (id, name, base humidity, base temperature, profile)
    (1, "Living room", 54, 20.5, "living"),
    (2, "Bedroom", 61, 18.5, "bedroom"),
    (3, "Bathroom", 63, 21.5, "bathroom"),
    (4, "Kitchen", 56, 20.0, "kitchen"),
    (5, "Office", 66, 19.5, "damp"),
]


def _bump(hour: float, center: float, width: float) -> float:
    """Smooth daily bump peaking at `center` (hours), wrapping around midnight."""
    distance = min(abs(hour - center), 24 - abs(hour - center))
    return math.exp(-((distance / width) ** 2))


def seed_demo(storage: Storage, days: int = 120) -> None:
    rng = random.Random(42)
    storage.upsert_zones([{"id": rid, "name": name, "type": "HEATING"} for rid, name, *_ in DEMO_ROOMS])
    now = int(time.time()) // 900 * 900
    start = now - days * 86400
    outages = {
        3: [(now - 2 * 86400 - 5 * 3600, now - 2 * 86400 - 3 * 3600 - 45 * 60),
            (now - 2 * 86400 - 2 * 3600, now - 2 * 86400 - 40 * 60)],
        4: [(now - 90 * 60, now + 1)],  # still offline
    }
    for rid, intervals in outages.items():
        storage.add_disconnections(rid, intervals)
    storage.set_meta("zone_health", {
        str(rid): {"online": rid != 4, "battery_low": rid == 5, "updated_at": time.time()} for rid, *_ in DEMO_ROOMS
    })
    for rid, _name, base_h, base_t, profile in DEMO_ROOMS:
        rows = []
        drift = 0.0
        for ts in range(start, now + 1, 900):
            if any(s <= ts < e for s, e in outages.get(rid, [])):
                continue
            local = datetime.fromtimestamp(ts)
            hour = local.hour + local.minute / 60
            season = math.cos((local.timetuple().tm_yday - 15) / 365 * 2 * math.pi)  # 1 in mid-January
            drift = 0.97 * drift + rng.gauss(0, 0.6)  # slow weather-like wander
            heating = 1.5 * (_bump(hour, 7.5, 1.5) + _bump(hour, 19, 3))
            temperature = base_t + heating - 1.2 + drift * 0.15 + rng.gauss(0, 0.1)
            humidity = base_h + 4 * season + drift
            if profile == "bathroom":
                humidity += 22 * _bump(hour, 7.3, 0.6) + 12 * _bump(hour, 21.5, 0.5)
            elif profile == "bedroom":
                humidity += 6 * _bump(hour, 5, 3)
            elif profile == "kitchen":
                humidity += 9 * _bump(hour, 12.8, 0.7) + 11 * _bump(hour, 19.5, 0.8)
            elif profile == "damp":
                humidity += 3 * _bump(hour, 15, 4)
            humidity = max(25.0, min(95.0, humidity + rng.gauss(0, 0.8)))
            rows.append((ts, round(temperature, 2), round(humidity, 1)))
        storage.add_readings(rid, rows, "history")
    storage.set_meta("home", {"id": 0, "name": "Demo home", "generation": "PRE_LINE_X"})
    storage.set_meta("last_live_at", time.time())
    storage.set_meta("rate_limit", {"remaining": 63, "limit": 100, "updated_at": time.time()})
