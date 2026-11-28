"""tado REST API client and response parsers.

The API is rate limited (100 requests/day without an Auto-Assist subscription,
see https://help.tado.com/en/articles/12165739-limitation-for-rest-api-usage),
so every call is recorded and the `ratelimit` header is tracked.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime
from typing import Any

from .auth import TadoAuth
from .httpclient import request
from .storage import Storage

logger = logging.getLogger(__name__)

API_BASE = "https://my.tado.com/api/v2"
HOPS_BASE = "https://hops.tado.com"  # tado X generation

Reading = tuple[int, float | None, float | None]  # (epoch seconds, temperature °C, humidity %)


class ApiError(Exception):
    def __init__(self, status: int, url: str, body: Any):
        super().__init__(f"HTTP {status} for {url}: {body}")
        self.status = status


class RateLimited(Exception):
    def __init__(self, retry_after: int | None):
        super().__init__(f"tado API rate limit reached (retry in {retry_after}s)" if retry_after else "tado API rate limit reached")
        self.retry_after = retry_after


class TadoClient:
    def __init__(self, auth: TadoAuth, storage: Storage):
        self.auth = auth
        self.storage = storage

    def me(self) -> dict:
        return self._get(f"{API_BASE}/me", "me")

    def home(self, home_id: int) -> dict:
        return self._get(f"{API_BASE}/homes/{home_id}", "home")

    def zones(self, home_id: int) -> list[dict]:
        return self._get(f"{API_BASE}/homes/{home_id}/zones", "zones")

    def zone_states(self, home_id: int) -> dict:
        return self._get(f"{API_BASE}/homes/{home_id}/zoneStates", "zoneStates")

    def day_report(self, home_id: int, zone_id: int, day: date) -> dict:
        return self._get(
            f"{API_BASE}/homes/{home_id}/zones/{zone_id}/dayReport", "dayReport", params={"date": day.isoformat()}
        )

    def x_rooms(self, home_id: int) -> Any:
        return self._get(f"{HOPS_BASE}/homes/{home_id}/rooms", "xRooms")

    def _get(self, url: str, endpoint: str, params: dict | None = None) -> Any:
        for attempt in range(2):
            token = self.auth.access_token()
            resp = request("GET", url, params=params, headers={"Authorization": f"Bearer {token}"})
            self.storage.record_api_call(endpoint, resp.status)
            limit = parse_ratelimit(resp.headers.get("ratelimit"), resp.headers.get("ratelimit-policy"))
            if limit:
                self.storage.set_meta("rate_limit", {**limit, "updated_at": time.time()})
            if resp.status == 401 and attempt == 0:
                self.auth.invalidate_access_token()
                continue
            if resp.status == 429:
                raise RateLimited(limit.get("reset_seconds") if limit else None)
            if resp.status >= 400:
                raise ApiError(resp.status, url, resp.body)
            return resp.body
        raise ApiError(401, url, "unauthorized after token refresh")


# ----- parsers (pure functions) -------------------------------------------------


def parse_ratelimit(header: str | None, policy: str | None = None) -> dict:
    """Parse e.g. `"perday";r=0;t=123` (remaining, seconds until refill) and `"perday";q=100;w=86400`."""
    out: dict = {}
    if header:
        if (m := re.search(r"(?:^|;)\s*r=(\d+)", header)):
            out["remaining"] = int(m.group(1))
        if (m := re.search(r"(?:^|;)\s*t=(\d+)", header)):
            out["reset_seconds"] = int(m.group(1))
    if policy and (m := re.search(r"(?:^|;)\s*q=(\d+)", policy)):
        out["limit"] = int(m.group(1))
    return out


def parse_timestamp(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def parse_zone_states(body: dict) -> dict[int, Reading]:
    """Current readings per zone from GET /homes/{id}/zoneStates."""
    out: dict[int, Reading] = {}
    for zone_id, state in ((body or {}).get("zoneStates") or {}).items():
        sensors = (state or {}).get("sensorDataPoints") or {}
        temp = sensors.get("insideTemperature") or {}
        hum = sensors.get("humidity") or {}
        temperature = temp.get("celsius")
        humidity = hum.get("percentage")
        if temperature is None and humidity is None:
            continue
        ts = parse_timestamp(temp.get("timestamp")) or parse_timestamp(hum.get("timestamp")) or int(time.time())
        out[int(zone_id)] = (ts, _float(temperature), _float(humidity))
    return out


def parse_day_report(body: dict) -> list[Reading]:
    """15-minute temperature and humidity series from GET .../zones/{id}/dayReport."""
    measured = (body or {}).get("measuredData") or {}
    rows: dict[int, list] = {}

    for point in (measured.get("insideTemperature") or {}).get("dataPoints") or []:
        ts = parse_timestamp(point.get("timestamp"))
        value = point.get("value")
        celsius = value.get("celsius") if isinstance(value, dict) else value
        if ts is not None and celsius is not None:
            rows.setdefault(ts, [None, None])[0] = float(celsius)

    humidity = measured.get("humidity") or {}
    points = [
        (parse_timestamp(p.get("timestamp")), p.get("value"))
        for p in humidity.get("dataPoints") or []
        if isinstance(p.get("value"), (int, float))
    ]
    # tado reports humidity as a fraction ("UNIT_INTERVAL", e.g. 0.55) in day reports.
    as_fraction = humidity.get("percentageUnit") == "UNIT_INTERVAL" or (points and all(v <= 1 for _, v in points))
    for ts, value in points:
        if ts is not None:
            rows.setdefault(ts, [None, None])[1] = round(float(value) * 100, 2) if as_fraction else float(value)

    return [(ts, t, h) for ts, (t, h) in sorted(rows.items())]


def parse_disconnections(body: dict) -> list[tuple[int, int]]:
    """Intervals (start, end) during which the room's measuring device was offline, from a dayReport."""
    connected = ((body or {}).get("measuredData") or {}).get("measuringDeviceConnected") or {}
    intervals = []
    for interval in connected.get("dataIntervals") or []:
        if interval.get("value") is False:
            start, end = parse_timestamp(interval.get("from")), parse_timestamp(interval.get("to"))
            if start is not None and end is not None and end > start:
                intervals.append((start, end))
    return intervals


def parse_zone_links(body: dict) -> dict[int, bool]:
    """Whether each zone is currently reachable (`link.state` in zoneStates)."""
    out = {}
    for zone_id, state in ((body or {}).get("zoneStates") or {}).items():
        link = ((state or {}).get("link") or {}).get("state")
        if link in ("ONLINE", "OFFLINE"):
            out[int(zone_id)] = link == "ONLINE"
    return out


def parse_zone_devices(zones: list[dict]) -> dict[int, dict]:
    """Battery and connection state of each zone's devices, from GET /homes/{id}/zones."""
    out = {}
    for zone in zones or []:
        devices = zone.get("devices") or []
        batteries = [d["batteryState"] for d in devices if d.get("batteryState")]
        connections = [
            d["connectionState"].get("value") for d in devices if isinstance(d.get("connectionState"), dict)
        ]
        out[int(zone["id"])] = {
            "battery_low": any(b != "NORMAL" for b in batteries) if batteries else None,
            "devices_online": all(connections) if connections else None,
        }
    return out


def parse_x_rooms(body: Any) -> tuple[list[dict], dict[int, Reading]]:
    """Rooms and current readings from the tado X endpoint GET hops.tado.com/homes/{id}/rooms."""
    rooms = body if isinstance(body, list) else (body or {}).get("rooms") or []
    now = int(time.time())
    zones, readings = [], {}
    for room in rooms:
        room_id = room.get("id") or room.get("roomId")
        if room_id is None:
            continue
        zones.append({"id": int(room_id), "name": room.get("name") or room.get("roomName") or f"Room {room_id}", "type": "HEATING"})
        sensors = room.get("sensorDataPoints") or {}
        temperature = (sensors.get("insideTemperature") or {}).get("value")
        humidity = (sensors.get("humidity") or {}).get("percentage")
        if temperature is not None or humidity is not None:
            readings[int(room_id)] = (now, _float(temperature), _float(humidity))
    return zones, readings


def _float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None
