"""Assembles the JSON payload the dashboard renders."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from .config import Config
from .metrics import dew_point, humidity_status
from .storage import Storage

RANGES = {
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "90d": 90 * 86400,
    "365d": 365 * 86400,
}
DEFAULT_RANGE = "7d"


def choose_bucket(span: int) -> int:
    """Bucket size (seconds) keeping each series to a few hundred points."""
    if span <= 2 * 86400:
        return 900
    if span <= 8 * 86400:
        return 3600
    if span <= 31 * 86400:
        return 3 * 3600
    if span <= 92 * 86400:
        return 6 * 3600
    return 86400


def calendar_granularity(span: int) -> tuple[str, str]:
    """(granularity, strftime format shared by SQLite and Python) for the heatmap."""
    if span <= 2 * 86400:
        return "hour", "%Y-%m-%d %H:00"
    if span <= 92 * 86400:
        return "day", "%Y-%m-%d"
    return "week", "%Y-W%W"


def calendar_periods(start: int, end: int, granularity: str, fmt: str) -> list[dict]:
    """Every local-time period in [start, end], in order, so empty periods still get a column."""
    cursor = datetime.fromtimestamp(start)
    if granularity == "hour":
        cursor = cursor.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        cursor = cursor.replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    stop = datetime.fromtimestamp(end)
    periods: list[dict] = []
    seen: set[str] = set()
    while cursor <= stop:
        key = cursor.strftime(fmt)
        if key not in seen:
            seen.add(key)
            periods.append({"key": key, "start": int(cursor.timestamp() * 1000)})
        cursor += step
    return periods


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _share(values: list[float], threshold: float) -> float | None:
    return round(sum(v >= threshold for v in values) / len(values), 3) if values else None


def merge_intervals(intervals: list[tuple[int, int]], tolerance: int = 60) -> list[tuple[int, int]]:
    """Merge overlapping or touching intervals (tado splits outages at midnight)."""
    merged: list[list[int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + tolerance:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def offline_periods(storage: Storage, start: int, end: int) -> dict[int, list[tuple[int, int]]]:
    """Disconnections per zone within [start, end]. Time before a zone's first reading is
    dropped: tado reports a device as "disconnected" before it was even installed."""
    raw: dict[int, list[tuple[int, int]]] = {}
    for row in storage.disconnections(start, end):
        raw.setdefault(row["zone_id"], []).append((row["start_ts"], row["end_ts"]))
    first = storage.first_reading_ts()
    out = {}
    for zone_id, intervals in raw.items():
        floor = max(start, first.get(zone_id, start))
        clipped = [(max(s, floor), min(e, end)) for s, e in merge_intervals(intervals)]
        out[zone_id] = [(s, e) for s, e in clipped if e > s]
    return out


def build_dashboard(storage: Storage, cfg: Config, range_key: str, now: float | None = None) -> dict:
    span = RANGES.get(range_key, RANGES[DEFAULT_RANGE])
    end = int(now or time.time())
    start = end - span
    bucket = choose_bucket(span)
    grid_start = start // bucket * bucket
    timestamps = list(range(grid_start, end + 1, bucket))
    index = {ts: i for i, ts in enumerate(timestamps)}

    zones = storage.zones()
    series = {z["id"]: {"temperature": [None] * len(timestamps), "humidity": [None] * len(timestamps)} for z in zones}
    for row in storage.bucketed(grid_start, end + 1, bucket):
        i = index.get(row["bucket"])
        if i is None or row["zone_id"] not in series:
            continue
        series[row["zone_id"]]["temperature"][i] = _round(row["temperature"])
        series[row["zone_id"]]["humidity"][i] = _round(row["humidity"])

    granularity, fmt = calendar_granularity(span)
    periods = calendar_periods(start, end, granularity, fmt)
    period_index = {p["key"]: i for i, p in enumerate(periods)}
    calendar = {z["id"]: [None] * len(periods) for z in zones}
    for row in storage.calendar_humidity(start, end + 1, fmt):
        i = period_index.get(row["period"])
        if i is not None and row["zone_id"] in calendar:
            calendar[row["zone_id"]][i] = _round(row["humidity"])

    latest = storage.latest_readings()
    offline = offline_periods(storage, start, end)
    health = storage.get_meta("zone_health", {})
    rooms = []
    for zone in zones:
        hum = [v for v in series[zone["id"]]["humidity"] if v is not None]
        temp = [v for v in series[zone["id"]]["temperature"] if v is not None]
        cur = latest.get(zone["id"], {})
        zone_offline = offline.get(zone["id"], [])
        zone_health = health.get(str(zone["id"]), {})
        rooms.append(
            {
                "id": zone["id"],
                "name": zone["name"],
                "current": {
                    "temperature": _round(cur.get("temperature")),
                    "humidity": _round(cur.get("humidity")),
                    "dew_point": _round(dew_point(cur.get("temperature"), cur.get("humidity"))),
                    "status": humidity_status(cur.get("humidity"), cfg),
                    "temperature_at": cur.get("temperature_ts", 0) * 1000 or None,
                    "humidity_at": cur.get("humidity_ts", 0) * 1000 or None,
                },
                "stats": {
                    "humidity_avg": _round(sum(hum) / len(hum)) if hum else None,
                    "humidity_min": min(hum, default=None),
                    "humidity_max": max(hum, default=None),
                    "share_elevated": _share(hum, cfg.humidity_elevated),
                    "share_high": _share(hum, cfg.humidity_high),
                    "temperature_avg": _round(sum(temp) / len(temp)) if temp else None,
                    "temperature_min": min(temp, default=None),
                    "temperature_max": max(temp, default=None),
                    "offline_count": len(zone_offline),
                    "offline_seconds": sum(e - s for s, e in zone_offline),
                },
                "health": {
                    "online": zone_health.get("online"),
                    "battery_low": zone_health.get("battery_low"),
                },
                "offline": [[s * 1000, e * 1000] for s, e in zone_offline],
                "series": series[zone["id"]],
                "calendar": calendar[zone["id"]],
            }
        )

    return {
        "range": range_key if range_key in RANGES else DEFAULT_RANGE,
        "from": start * 1000,
        "to": end * 1000,
        "bucket": bucket,
        "timestamps": [ts * 1000 for ts in timestamps],
        "calendar": {"granularity": granularity, "periods": periods},
        "rooms": rooms,
    }
