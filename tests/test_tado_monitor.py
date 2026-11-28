import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from tado_monitor.api import (
    ApiError,
    parse_day_report,
    parse_disconnections,
    parse_ratelimit,
    parse_x_rooms,
    parse_zone_devices,
    parse_zone_links,
    parse_zone_states,
)
from tado_monitor.collector import Collector
from tado_monitor.config import Config
from tado_monitor.dashboard import build_dashboard, merge_intervals
from tado_monitor.metrics import dew_point, humidity_status
from tado_monitor.storage import Storage


class ParserTests(unittest.TestCase):
    def test_ratelimit_header(self):
        self.assertEqual(parse_ratelimit('"perday";r=123'), {"remaining": 123})
        self.assertEqual(parse_ratelimit('"perday";r=0;t=456'), {"remaining": 0, "reset_seconds": 456})
        self.assertEqual(parse_ratelimit(None, '"perday";q=100;w=86400'), {"limit": 100})
        self.assertEqual(parse_ratelimit(None), {})

    def test_zone_states(self):
        body = {
            "zoneStates": {
                "1": {"sensorDataPoints": {
                    "insideTemperature": {"celsius": 20.5, "timestamp": "2026-11-19T10:00:00.000Z"},
                    "humidity": {"type": "PERCENTAGE", "percentage": 64.2, "timestamp": "2026-11-19T10:00:00.000Z"},
                }},
                "2": {"sensorDataPoints": {}},
            }
        }
        readings = parse_zone_states(body)
        self.assertEqual(list(readings), [1])
        ts, temp, hum = readings[1]
        self.assertEqual(ts, int(datetime.fromisoformat("2026-11-19T10:00:00+00:00").timestamp()))
        self.assertEqual((temp, hum), (20.5, 64.2))

    def test_day_report_merges_series_and_scales_fraction(self):
        body = {"measuredData": {
            "insideTemperature": {"dataPoints": [
                {"timestamp": "2026-11-18T00:00:00.000Z", "value": {"celsius": 19.0, "fahrenheit": 66.2}},
                {"timestamp": "2026-11-18T00:15:00.000Z", "value": {"celsius": 19.1, "fahrenheit": 66.4}},
            ]},
            "humidity": {"percentageUnit": "UNIT_INTERVAL", "dataPoints": [
                {"timestamp": "2026-11-18T00:00:00.000Z", "value": 0.612},
                {"timestamp": "2026-11-18T00:30:00.000Z", "value": 0.6},
            ]},
        }}
        rows = parse_day_report(body)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][1:], (19.0, 61.2))
        self.assertEqual(rows[1][1:], (19.1, None))
        self.assertEqual(rows[2][1:], (None, 60.0))

    def test_day_report_percent_values_left_alone(self):
        body = {"measuredData": {"humidity": {"dataPoints": [{"timestamp": "2026-11-18T00:00:00Z", "value": 55.0}]}}}
        self.assertEqual(parse_day_report(body)[0][2], 55.0)

    def test_disconnections(self):
        body = {"measuredData": {"measuringDeviceConnected": {"dataIntervals": [
            {"from": "2026-11-20T00:00:00Z", "to": "2026-11-20T11:15:00Z", "value": True},
            {"from": "2026-11-20T11:15:00Z", "to": "2026-11-20T12:31:00Z", "value": False},
            {"from": "2026-11-20T12:31:00Z", "to": "2026-11-21T00:00:00Z", "value": True},
        ]}}}
        (start, end), = parse_disconnections(body)
        self.assertEqual(end - start, 76 * 60)

    def test_zone_links_and_devices(self):
        body = {"zoneStates": {"1": {"link": {"state": "ONLINE"}}, "2": {"link": {"state": "OFFLINE", "reason": {}}}, "3": {}}}
        self.assertEqual(parse_zone_links(body), {1: True, 2: False})
        zones = [
            {"id": 1, "devices": [{"batteryState": "NORMAL", "connectionState": {"value": True}}]},
            {"id": 2, "devices": [{"batteryState": "LOW", "connectionState": {"value": False}}]},
            {"id": 3, "devices": []},
        ]
        self.assertEqual(parse_zone_devices(zones), {
            1: {"battery_low": False, "devices_online": True},
            2: {"battery_low": True, "devices_online": False},
            3: {"battery_low": None, "devices_online": None},
        })

    def test_x_rooms(self):
        zones, readings = parse_x_rooms([
            {"id": 3, "name": "Bedroom", "sensorDataPoints": {"insideTemperature": {"value": 18.2}, "humidity": {"percentage": 71}}},
        ])
        self.assertEqual(zones, [{"id": 3, "name": "Bedroom", "type": "HEATING"}])
        self.assertEqual(readings[3][1:], (18.2, 71.0))


class MetricsTests(unittest.TestCase):
    def test_dew_point(self):
        self.assertAlmostEqual(dew_point(20.0, 60.0), 12.0, delta=0.1)
        self.assertIsNone(dew_point(20.0, None))

    def test_status(self):
        cfg = Config()
        self.assertEqual(humidity_status(25, cfg), "dry")
        self.assertEqual(humidity_status(50, cfg), "ok")
        self.assertEqual(humidity_status(60, cfg), "elevated")
        self.assertEqual(humidity_status(75, cfg), "high")
        self.assertEqual(humidity_status(None, cfg), "unknown")


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(data_dir=Path(self._tmp.name))
        self.storage = Storage(self.cfg.db_path)
        self.storage.upsert_zones([{"id": 1, "name": "Living", "type": "HEATING"}, {"id": 2, "name": "Bath", "type": "HEATING"}])

    def tearDown(self):
        self._tmp.cleanup()


class StorageTests(StorageTestCase):
    def test_upsert_merges_partial_readings(self):
        self.storage.add_readings(1, [(1000, 20.0, None)], "history")
        self.storage.add_readings(1, [(1000, None, 55.0)], "history")
        latest = self.storage.latest_readings()[1]
        self.assertEqual((latest["temperature"], latest["humidity"]), (20.0, 55.0))

    def test_merge_intervals(self):
        self.assertEqual(merge_intervals([(5000, 6000), (0, 1000), (1000, 2000)]), [(0, 2000), (5000, 6000)])

    def test_dashboard_offline_merged_and_clipped_to_first_reading(self):
        now = int(time.time())
        first = now - 10 * 3600
        self.storage.add_readings(2, [(first, 20.0, 50.0), (now - 600, 20.0, 50.0)], "history")
        midnight_split = now - 4 * 3600
        self.storage.add_disconnections(2, [
            (now - 20 * 3600, first + 3600),          # before install -> clipped to first reading
            (now - 5 * 3600, midnight_split),         # outage split by tado at "midnight"...
            (midnight_split, now - 3 * 3600),         # ...and its continuation
        ])
        self.storage.set_meta("zone_health", {"2": {"online": False, "battery_low": True}})
        bath = next(r for r in build_dashboard(self.storage, self.cfg, "24h", now=now)["rooms"] if r["id"] == 2)
        self.assertEqual(bath["offline"], [[first * 1000, (first + 3600) * 1000], [(now - 5 * 3600) * 1000, (now - 3 * 3600) * 1000]])
        self.assertEqual(bath["stats"]["offline_count"], 2)
        self.assertEqual(bath["stats"]["offline_seconds"], 3 * 3600)
        self.assertEqual(bath["health"], {"online": False, "battery_low": True})

    def test_old_day_reports_are_refetched_after_version_bump(self):
        with self.storage._conn() as conn:
            conn.execute("INSERT INTO day_reports (zone_id, day, fetched_at, points, version) VALUES (1, '2026-11-01', 0, 96, 1)")
            conn.execute("INSERT INTO day_reports (zone_id, day, fetched_at, points, error, version) VALUES (1, '2026-10-01', 0, 0, 'HTTP 404', 1)")
        self.assertEqual(self.storage.fetched_days(), {(1, "2026-10-01")})
        self.storage.mark_day_report(1, "2026-11-01", 96)
        self.assertIn((1, "2026-11-01"), self.storage.fetched_days())

    def test_dashboard_buckets_and_stats(self):
        now = int(time.time())
        rows = [(now - 3600 * h, 20.0, 50.0 if h % 2 else 72.0) for h in range(1, 24)]
        self.storage.add_readings(2, rows, "history")
        data = build_dashboard(self.storage, self.cfg, "24h", now=now)
        bath = next(r for r in data["rooms"] if r["id"] == 2)
        self.assertEqual(data["bucket"], 900)
        self.assertEqual(len(bath["series"]["humidity"]), len(data["timestamps"]))
        self.assertEqual(bath["current"]["humidity"], 50.0)  # newest reading (h=1)
        self.assertEqual(bath["current"]["status"], "ok")
        self.assertAlmostEqual(bath["stats"]["share_high"], 11 / 23, places=2)  # even hours are 72%
        self.assertEqual(data["calendar"]["granularity"], "hour")
        self.assertTrue(any(v is not None for v in bath["calendar"]))


class FakeClient:
    def __init__(self, storage):
        self.storage = storage
        self.calls = []
        self.fail_day_reports = False

    def _call(self, name):
        self.calls.append(name)
        self.storage.record_api_call(name, 200)

    def me(self):
        self._call("me")
        return {"homes": [{"id": 7, "name": "Home"}]}

    def home(self, home_id):
        self._call("home")
        return {"name": "Home", "generation": "PRE_LINE_X"}

    def zones(self, home_id):
        self._call("zones")
        return [{"id": 1, "name": "Living", "type": "HEATING"}, {"id": 0, "name": "Water", "type": "HOT_WATER"}]

    def zone_states(self, home_id):
        self._call("zoneStates")
        stamp = datetime.now(timezone.utc).isoformat()
        sensors = {
            "insideTemperature": {"celsius": 21.0, "timestamp": stamp},
            "humidity": {"percentage": 58.0, "timestamp": stamp},
        }
        return {"zoneStates": {
            "1": {"sensorDataPoints": sensors, "link": {"state": "ONLINE"}},
            "2": {"sensorDataPoints": sensors, "link": {"state": "OFFLINE"}},
        }}

    def day_report(self, home_id, zone_id, day: date):
        self._call(f"dayReport:{zone_id}:{day}")
        if self.fail_day_reports:
            raise ApiError(404, "dayReport", "not found")
        return {"measuredData": {"humidity": {"percentageUnit": "UNIT_INTERVAL", "dataPoints": [
            {"timestamp": f"{day.isoformat()}T12:00:00Z", "value": 0.6}]}}}


class FakeAuth:
    authenticated = True

    def add_login_listener(self, _cb):
        pass


class CollectorTests(StorageTestCase):
    def make(self, **overrides):
        for key, value in overrides.items():
            setattr(self.cfg, key, value)
        self.storage = Storage(self.cfg.db_path)
        client = FakeClient(self.storage)
        return Collector(self.cfg, FakeAuth(), client, self.storage), client

    def test_first_tick_discovers_home_polls_and_backfills_newest_day(self):
        collector, client = self.make(backfill_days=3)
        delay = collector.tick()
        self.assertEqual(client.calls[:4], ["me", "home", "zones", "zoneStates"])
        self.assertTrue(client.calls[4].startswith("dayReport:"))
        self.assertEqual(delay, 3)  # more backfill pending
        # Hot water zone is ignored.
        self.assertEqual([z["id"] for z in self.storage.zones()], [1, 2])

    def test_backfill_respects_quota_floor(self):
        # 100 limit, floor = 10 reserve + 48 live calls; pretend 45 requests remain.
        collector, client = self.make(backfill_days=5)
        self.storage.set_meta("rate_limit", {"remaining": 45, "updated_at": time.time()})
        collector.tick()
        self.assertFalse(any(c.startswith("dayReport") for c in client.calls))

    def test_backfill_disabled_after_repeated_client_errors(self):
        collector, client = self.make(backfill_days=5)
        client.fail_day_reports = True
        for _ in range(5):
            collector.tick()
        self.assertTrue(self.storage.get_meta("history_disabled"))
        today = date.today().isoformat()
        history_calls = [c for c in client.calls if c.startswith("dayReport") and not c.endswith(today)]
        self.assertEqual(len(history_calls), 3)

    def test_first_poll_fills_todays_gap_without_marking_day_done(self):
        collector, client = self.make(backfill_days=1)
        for zone_id in (1, 2):  # history already complete
            self.storage.mark_day_report(zone_id, collector._history_days(time.time())[0].isoformat(), 96)
        for _ in range(10):
            if collector.tick() != 3:  # 3 s = more backfill work pending
                break
        today = date.today().isoformat()
        day_calls = [c for c in client.calls if c.startswith("dayReport")]
        self.assertEqual(day_calls, [f"dayReport:1:{today}", f"dayReport:2:{today}"])
        self.assertNotIn((1, today), self.storage.fetched_days())
        self.assertEqual(self.storage.get_meta("zone_health")["2"]["online"], False)

    def test_stale_quota_header_does_not_block_polling(self):
        # Regression: tado reported 752 left of 1000, then the monitor was stopped for hours.
        # 257 calls in the last 24 h exceeded the *configured* 100 and polling deadlocked.
        collector, client = self.make(backfill_days=2)
        self.storage.set_meta("home", {"id": 7, "name": "Home", "generation": "PRE_LINE_X"})
        self.storage.set_meta("zones_refreshed_at", time.time())
        self.storage.set_meta("rate_limit", {"remaining": 752, "limit": 1000, "updated_at": time.time() - 9 * 3600})
        for _ in range(257):
            self.storage.record_api_call("dayReport", 200)
        self.assertEqual(collector.remaining_requests(), 1000 - 257)
        collector.tick()
        self.assertEqual(client.calls[0], "zoneStates")
        self.assertTrue(client.calls[1].startswith("dayReport:"))

    def test_fresh_exhausted_header_skips_live_poll(self):
        collector, client = self.make()
        self.storage.set_meta("home", {"id": 7, "name": "Home", "generation": "PRE_LINE_X"})
        self.storage.set_meta("zones_refreshed_at", time.time())
        self.storage.set_meta("rate_limit", {"remaining": 0, "limit": 100, "updated_at": time.time()})
        collector.tick()
        self.assertEqual(client.calls, [])

    def test_latest_gap_end(self):
        self.storage.add_readings(1, [(1300, 20.0, 50.0), (1400, 20.0, 50.0), (2000, 20.0, 50.0)], "live")
        self.assertEqual(self.storage.latest_gap_end(1, 1000, 3000, 250), 2000)  # 1400 -> 2000
        self.assertEqual(self.storage.latest_gap_end(1, 1000, 3000, 700), None)  # trailing hole ignored
        self.assertIsNone(self.storage.latest_gap_end(2, 1000, 3000, 250))

    def test_hole_tado_cannot_fill_is_not_refetched(self):
        # Zone 1 has a hole this morning that today's report doesn't fill (device was offline).
        collector, client = self.make(backfill_days=1)
        for zone_id in (1, 2):
            self.storage.mark_day_report(zone_id, collector._history_days(time.time())[0].isoformat(), 96)
        now = time.time()
        midnight = int(datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        if now - midnight < 10000:
            self.skipTest("too early in the day for this scenario")
        self.storage.set_meta("home", {"id": 7, "name": "Home", "generation": "PRE_LINE_X"})
        for zone_id in (1, 2):
            self.storage.add_readings(zone_id, [(t, 20.0, 50.0) for t in range(midnight, int(now), 900)], "history")
        with self.storage._conn() as conn:  # carve a 2 h hole in zone 1, closed by later readings
            conn.execute("DELETE FROM readings WHERE zone_id = 1 AND ts > ? AND ts < ?", (midnight + 900, midnight + 9000))
        collector._queue_today_gaps(now)
        self.assertEqual(collector._today_queue, [1])
        collector._backfill_step(now)  # fetches today's report for zone 1 (fake has no data there)
        collector._queue_today_gaps(now + 600)
        self.assertEqual(collector._today_queue, [])

    def test_backfill_order_newest_first(self):
        collector, _ = self.make(backfill_days=2)
        now = datetime(2026, 11, 19, 12, 0).timestamp()
        self.assertEqual(collector.next_backfill_item(now), (1, date(2026, 11, 18)))
        self.storage.mark_day_report(1, "2026-11-18", 96)
        self.assertEqual(collector.next_backfill_item(now), (2, date(2026, 11, 18)))


if __name__ == "__main__":
    unittest.main()
