"""Background collector: live polling plus quota-aware history backfill.

Request budget (free tier = 100/day):
  * live: one zoneStates call per poll interval covers every room (48/day at 30 min);
  * history: one dayReport call per room per completed day gives 15-minute
    resolution. It only runs while the remaining quota stays above
    `request_reserve + live_calls_per_day`, so it never starves live polling.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta

from .api import (
    ApiError,
    RateLimited,
    TadoClient,
    parse_day_report,
    parse_disconnections,
    parse_x_rooms,
    parse_zone_devices,
    parse_zone_links,
    parse_zone_states,
)
from .auth import NotAuthenticated, TadoAuth
from .config import Config
from .storage import Storage

logger = logging.getLogger(__name__)

HISTORY_ZONE_TYPES = {"HEATING", "AIR_CONDITIONING"}
GENERATION_X = "LINE_X"
# Zone list + device battery/connection state (1 request each time).
ZONES_REFRESH_SECONDS = 6 * 3600
# A hole in today's readings shorter than this is normal sensor cadence, not missing data.
MIN_HOLE_SECONDS = 45 * 60
BACKFILL_PAUSE_SECONDS = 3
ERROR_RETRY_SECONDS = 300
# Rate-limit header values older than this are considered stale.
RATE_LIMIT_FRESHNESS_SECONDS = 2 * 3600
# Give up on history after this many consecutive client errors without any success.
HISTORY_FAILURE_LIMIT = 3


class Collector:
    def __init__(self, cfg: Config, auth: TadoAuth, client: TadoClient, storage: Storage):
        self.cfg = cfg
        self.auth = auth
        self.client = client
        self.storage = storage
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_live_at = 0.0
        self._history_failures = 0
        self._today_queue: list[int] = []
        self._today_fetched: dict[int, float] = {}  # zone -> when today's report was last fetched
        self.blocked_until = 0.0
        self.last_error: str | None = None
        self.last_error_at: float | None = None
        auth.add_login_listener(self.wake)

    # ----- lifecycle --------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            delay = self.tick()
            self._wake.wait(timeout=max(1.0, delay))
            self._wake.clear()

    # ----- scheduling -------------------------------------------------------

    def tick(self) -> float:
        """Do whatever work is due; return the number of seconds until the next tick."""
        now = time.time()
        if not self.auth.authenticated:
            return 3600  # woken up by the login listener
        if now < self.blocked_until:
            return self.blocked_until - now
        try:
            self._ensure_home(now)
            if now >= self._next_live_at:
                if self.can_poll_live(now):
                    self._poll_live()
                else:
                    logger.info("Skipping live poll: daily API quota exhausted")
                self._next_live_at = now + self.cfg.poll_interval_minutes * 60
            if self._backfill_step(now):
                return BACKFILL_PAUSE_SECONDS
            self.last_error = None
        except RateLimited as exc:
            self.blocked_until = now + (exc.retry_after or 3600)
            self._record_error(str(exc))
            return self.blocked_until - now
        except NotAuthenticated as exc:
            self._record_error(str(exc))
            return 3600
        except Exception as exc:  # network errors, unexpected payloads: retry later
            logger.exception("Collector error")
            self._record_error(str(exc))
            return ERROR_RETRY_SECONDS
        return max(1.0, self._next_live_at - time.time())

    def _record_error(self, message: str) -> None:
        self.last_error = message
        self.last_error_at = time.time()

    # ----- quota ------------------------------------------------------------

    def reported_remaining(self, now: float) -> int | None:
        """Remaining quota from tado's last `ratelimit` header, if recent enough to trust."""
        rate = self.storage.get_meta("rate_limit")
        if rate and rate.get("remaining") is not None and now - rate["updated_at"] < RATE_LIMIT_FRESHNESS_SECONDS:
            return int(rate["remaining"])
        return None

    def daily_limit(self) -> int:
        """The quota tado last reported (e.g. 1000 with a subscription), else the configured fallback."""
        rate = self.storage.get_meta("rate_limit") or {}
        return int(rate.get("limit") or self.cfg.daily_request_limit)

    def remaining_requests(self, now: float | None = None) -> int:
        now = now or time.time()
        reported = self.reported_remaining(now)
        if reported is not None:
            return reported
        return self.daily_limit() - self.storage.count_api_calls(since=now - 86400)

    def can_poll_live(self, now: float) -> bool:
        # Live polling is the core service: only skip it when tado itself recently said the
        # quota is spent. Local estimates must never block it, otherwise no request is ever
        # sent and the quota information can never refresh. A real 429 sets blocked_until.
        reported = self.reported_remaining(now)
        return reported is None or reported > 1

    def backfill_floor(self) -> int:
        return self.cfg.request_reserve + self.cfg.live_calls_per_day

    # ----- home & zones -----------------------------------------------------

    def _ensure_home(self, now: float) -> dict:
        home = self.storage.get_meta("home")
        if home is None:
            me = self.client.me()
            homes = me.get("homes") or []
            if not homes:
                raise RuntimeError("This tado account has no home")
            if self.cfg.home_id is not None:
                matches = [h for h in homes if h.get("id") == self.cfg.home_id]
                if not matches:
                    raise RuntimeError(f"home_id {self.cfg.home_id} not found; available: {homes}")
                selected = matches[0]
            else:
                selected = homes[0]
                if len(homes) > 1:
                    logger.warning("Several homes found %s; using %s (set home_id to choose)", homes, selected)
            details = self.client.home(selected["id"])
            home = {
                "id": selected["id"],
                "name": details.get("name") or selected.get("name"),
                "generation": details.get("generation", "PRE_LINE_X"),
            }
            self.storage.set_meta("home", home)
            logger.info("Using home %s (%s)", home["name"], home["generation"])

        if home["generation"] != GENERATION_X:
            refreshed = self.storage.get_meta("zones_refreshed_at", 0)
            if now - refreshed > ZONES_REFRESH_SECONDS:
                raw = [z for z in self.client.zones(home["id"]) if z.get("type") in HISTORY_ZONE_TYPES]
                zones = [{"id": z["id"], "name": z["name"], "type": z.get("type")} for z in raw]
                self.storage.upsert_zones(zones)
                self._update_health(parse_zone_devices(raw))
                self.storage.set_meta("zones_refreshed_at", now)
                logger.info("Zones: %s", ", ".join(z["name"] for z in zones))
        return home

    def _update_health(self, updates: dict[int, dict]) -> None:
        """Merge per-zone health fields (online, battery_low, devices_online) into meta."""
        health = self.storage.get_meta("zone_health", {})
        now = time.time()
        for zone_id, fields in updates.items():
            entry = health.setdefault(str(zone_id), {})
            entry.update(fields)
            entry["updated_at"] = now
        self.storage.set_meta("zone_health", health)

    # ----- live readings ----------------------------------------------------

    def _poll_live(self) -> None:
        home = self.storage.get_meta("home")
        if home["generation"] == GENERATION_X:
            zones, readings = parse_x_rooms(self.client.x_rooms(home["id"]))
            self.storage.upsert_zones(zones)
        else:
            body = self.client.zone_states(home["id"])
            readings = parse_zone_states(body)
            links = parse_zone_links(body)
            self._update_health({zid: {"online": online} for zid, online in links.items()})
            for zone_id, online in links.items():
                if not online:
                    logger.warning("Zone %s is offline", zone_id)
        known = {z["id"] for z in self.storage.zones()}
        for zone_id, reading in readings.items():
            if zone_id in known:
                self.storage.add_readings(zone_id, [reading], "live")
        now = time.time()
        self.storage.set_meta("last_live_at", now)
        logger.info("Live poll: %d rooms", len(readings))
        self._queue_today_gaps(now)

    def _queue_today_gaps(self, now: float) -> None:
        """Queue today's partial report for rooms whose readings today have a hole that has
        closed since we last fetched their report (monitor restart, network outage, device
        reconnected). Otherwise the hole would only be filled by tomorrow's nightly fetch.
        Holes that tado's report cannot fill (device offline) are not fetched again."""
        if not self.history_enabled():
            return
        midnight = int(datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        max_gap = max(2 * self.cfg.poll_interval_minutes * 60, MIN_HOLE_SECONDS)
        added = []
        for zone in self.storage.zones():
            zone_id = zone["id"]
            closed_at = self.storage.latest_gap_end(zone_id, midnight, int(now), max_gap)
            if closed_at and closed_at > self._today_fetched.get(zone_id, 0) and zone_id not in self._today_queue:
                added.append(zone_id)
        if added:
            self._today_queue.extend(added)
            logger.info("Filling today's missing readings for zones %s", added)

    # ----- history backfill -------------------------------------------------

    def history_enabled(self) -> bool:
        return self.cfg.backfill_days > 0 and not self.storage.get_meta("history_disabled", False)

    def history_progress(self, now: float | None = None) -> dict:
        zones = self.storage.zones()
        days = self._history_days(now or time.time())
        wanted = {(z["id"], d.isoformat()) for z in zones for d in days}
        done = len(wanted & self.storage.fetched_days())
        return {"enabled": self.history_enabled(), "done": done, "total": len(wanted)}

    def _history_days(self, now: float) -> list[date]:
        local = datetime.fromtimestamp(now)
        # Wait until 01:00 before fetching yesterday so its report is complete.
        latest = local.date() - timedelta(days=1 if local.hour >= 1 else 2)
        return [latest - timedelta(days=offset) for offset in range(self.cfg.backfill_days)]

    def next_backfill_item(self, now: float) -> tuple[int, date] | None:
        """Most recent missing (zone, day) first, so yesterday is always completed before older days."""
        zones = self.storage.zones()
        done = self.storage.fetched_days()
        for day in self._history_days(now):
            for zone in zones:
                if (zone["id"], day.isoformat()) not in done:
                    return zone["id"], day
        return None

    def _backfill_step(self, now: float) -> bool:
        """Fetch one day report. Return True if more backfill work should follow right away."""
        if not self.history_enabled() or self.remaining_requests(now) <= self.backfill_floor():
            return False
        home = self.storage.get_meta("home")

        if self._today_queue:
            # Today's partial report: not marked as fetched, so the complete one is still
            # downloaded tomorrow.
            zone_id = self._today_queue.pop(0)
            day = datetime.fromtimestamp(now).date()
            self._today_fetched[zone_id] = time.time()
            try:
                body = self.client.day_report(home["id"], zone_id, day)
            except ApiError as exc:
                if 400 <= exc.status < 500:
                    logger.warning("Today's report for zone %s failed: HTTP %s", zone_id, exc.status)
                    return True
                raise
            rows = self._store_day_report(zone_id, body)
            logger.info("Today so far, zone %s: %d points", zone_id, len(rows))
            return True

        item = self.next_backfill_item(now)
        if item is None:
            return False
        zone_id, day = item
        try:
            body = self.client.day_report(home["id"], zone_id, day)
        except ApiError as exc:
            if 400 <= exc.status < 500:
                self.storage.mark_day_report(zone_id, day.isoformat(), 0, error=f"HTTP {exc.status}")
                self._history_failures += 1
                if self._history_failures >= HISTORY_FAILURE_LIMIT and not self.storage.has_successful_day_report():
                    logger.warning("dayReport not available for this home; history backfill disabled")
                    self.storage.set_meta("history_disabled", True)
                    return False
                return True
            raise
        rows = self._store_day_report(zone_id, body)
        self.storage.mark_day_report(zone_id, day.isoformat(), len(rows))
        self._history_failures = 0
        logger.info("History %s zone %s: %d points", day, zone_id, len(rows))
        return True

    def _store_day_report(self, zone_id: int, body: dict) -> list:
        rows = parse_day_report(body)
        self.storage.add_readings(zone_id, rows, "history")
        offline = parse_disconnections(body)
        self.storage.add_disconnections(zone_id, offline)
        if offline:
            logger.info("Zone %s was offline %d time(s) in this report", zone_id, len(offline))
        return rows
