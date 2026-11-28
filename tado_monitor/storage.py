"""SQLite persistence for zones, readings, fetched day reports and API usage."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS zones (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    type       TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS readings (
    zone_id     INTEGER NOT NULL,
    ts          INTEGER NOT NULL,
    temperature REAL,
    humidity    REAL,
    source      TEXT NOT NULL,
    PRIMARY KEY (zone_id, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS day_reports (
    zone_id    INTEGER NOT NULL,
    day        TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    points     INTEGER NOT NULL,
    error      TEXT,
    PRIMARY KEY (zone_id, day)
);
CREATE TABLE IF NOT EXISTS disconnections (
    zone_id  INTEGER NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts   INTEGER NOT NULL,
    PRIMARY KEY (zone_id, start_ts)
);
CREATE TABLE IF NOT EXISTS api_calls (
    ts       INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    status   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS api_calls_ts ON api_calls (ts);
"""


# Bump when day reports start yielding new data, so already fetched days are fetched again.
# 2: device disconnection intervals.
DAY_REPORT_VERSION = 2


class Storage:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(day_reports)")}
            if "version" not in columns:
                conn.execute("ALTER TABLE day_reports ADD COLUMN version INTEGER NOT NULL DEFAULT 1")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ----- meta -------------------------------------------------------------

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    # ----- zones ------------------------------------------------------------

    def upsert_zones(self, zones: Iterable[dict]) -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.executemany(
                """INSERT INTO zones (id, name, type, updated_at) VALUES (:id, :name, :type, :now)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name, type = excluded.type, updated_at = excluded.updated_at""",
                [{"id": z["id"], "name": z["name"], "type": z.get("type"), "now": now} for z in zones],
            )

    def zones(self) -> list[dict]:
        with self._conn() as conn:
            return [dict(r) for r in conn.execute("SELECT id, name, type FROM zones ORDER BY id")]

    # ----- readings ---------------------------------------------------------

    def add_readings(self, zone_id: int, rows: Iterable[tuple[int, float | None, float | None]], source: str) -> int:
        params = [(zone_id, ts, t, h, source) for ts, t, h in rows if t is not None or h is not None]
        with self._conn() as conn:
            conn.executemany(
                """INSERT INTO readings (zone_id, ts, temperature, humidity, source) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(zone_id, ts) DO UPDATE SET
                       temperature = COALESCE(excluded.temperature, readings.temperature),
                       humidity    = COALESCE(excluded.humidity, readings.humidity)""",
                params,
            )
        return len(params)

    def latest_readings(self) -> dict[int, dict]:
        out: dict[int, dict] = {}
        with self._conn() as conn:
            for column in ("temperature", "humidity"):
                rows = conn.execute(
                    f"""SELECT r.zone_id, r.ts, r.{column} AS value FROM readings r
                        JOIN (SELECT zone_id, MAX(ts) AS ts FROM readings WHERE {column} IS NOT NULL GROUP BY zone_id) m
                          ON m.zone_id = r.zone_id AND m.ts = r.ts"""
                )
                for row in rows:
                    entry = out.setdefault(row["zone_id"], {})
                    entry[column] = row["value"]
                    entry[f"{column}_ts"] = row["ts"]
        return out

    def bucketed(self, start: int, end: int, bucket: int) -> list[sqlite3.Row]:
        """Average temperature/humidity per zone per fixed-size time bucket."""
        with self._conn() as conn:
            return conn.execute(
                """SELECT zone_id, (ts / :b) * :b AS bucket, AVG(temperature) AS temperature, AVG(humidity) AS humidity
                   FROM readings WHERE ts >= :start AND ts < :end
                   GROUP BY zone_id, bucket ORDER BY zone_id, bucket""",
                {"b": bucket, "start": start, "end": end},
            ).fetchall()

    def calendar_humidity(self, start: int, end: int, fmt: str) -> list[sqlite3.Row]:
        """Average humidity per zone per local-time calendar period (strftime format)."""
        with self._conn() as conn:
            return conn.execute(
                """SELECT zone_id, strftime(:fmt, ts, 'unixepoch', 'localtime') AS period, AVG(humidity) AS humidity
                   FROM readings WHERE ts >= :start AND ts < :end AND humidity IS NOT NULL
                   GROUP BY zone_id, period""",
                {"fmt": fmt, "start": start, "end": end},
            ).fetchall()

    def raw_readings(self, start: int, end: int) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                """SELECT r.ts, r.zone_id, z.name AS zone, r.temperature, r.humidity, r.source
                   FROM readings r LEFT JOIN zones z ON z.id = r.zone_id
                   WHERE r.ts >= ? AND r.ts < ? ORDER BY r.ts, r.zone_id""",
                (start, end),
            ).fetchall()

    def latest_gap_end(self, zone_id: int, start: int, end: int, max_gap: int) -> int | None:
        """Timestamp of the reading that closes the most recent hole longer than `max_gap`
        in [start, end] (the stretch from `start` to the first reading counts as a hole).
        A trailing hole that no reading has closed yet is ignored."""
        with self._conn() as conn:
            ts = [r[0] for r in conn.execute(
                "SELECT ts FROM readings WHERE zone_id = ? AND ts >= ? AND ts <= ? ORDER BY ts", (zone_id, start, end)
            )]
        points = [start, *ts]
        closing = [b for a, b in zip(points, points[1:]) if b - a > max_gap]
        return closing[-1] if closing else None

    def first_reading_ts(self) -> dict[int, int]:
        with self._conn() as conn:
            return {r[0]: r[1] for r in conn.execute("SELECT zone_id, MIN(ts) FROM readings GROUP BY zone_id")}

    # ----- disconnections ---------------------------------------------------

    def add_disconnections(self, zone_id: int, intervals: Iterable[tuple[int, int]]) -> None:
        with self._conn() as conn:
            conn.executemany(
                """INSERT INTO disconnections (zone_id, start_ts, end_ts) VALUES (?, ?, ?)
                   ON CONFLICT(zone_id, start_ts) DO UPDATE SET end_ts = MAX(end_ts, excluded.end_ts)""",
                [(zone_id, start, end) for start, end in intervals],
            )

    def disconnections(self, start: int, end: int) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                """SELECT zone_id, start_ts, end_ts FROM disconnections
                   WHERE end_ts > ? AND start_ts < ? ORDER BY zone_id, start_ts""",
                (start, end),
            ).fetchall()

    def reading_count(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]

    # ----- day reports ------------------------------------------------------

    def mark_day_report(self, zone_id: int, day: str, points: int, error: str | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO day_reports (zone_id, day, fetched_at, points, error, version) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(zone_id, day) DO UPDATE SET fetched_at = excluded.fetched_at,
                       points = excluded.points, error = excluded.error, version = excluded.version""",
                (zone_id, day, int(time.time()), points, error, DAY_REPORT_VERSION),
            )

    def has_successful_day_report(self) -> bool:
        with self._conn() as conn:
            return conn.execute("SELECT 1 FROM day_reports WHERE error IS NULL LIMIT 1").fetchone() is not None

    def fetched_days(self) -> set[tuple[int, str]]:
        """Days that need no (re)fetch: up to date, or failed with a client error (e.g. before installation)."""
        with self._conn() as conn:
            return {
                (r["zone_id"], r["day"])
                for r in conn.execute(
                    "SELECT zone_id, day FROM day_reports WHERE version >= ? OR error IS NOT NULL", (DAY_REPORT_VERSION,)
                )
            }

    # ----- API usage --------------------------------------------------------

    def record_api_call(self, endpoint: str, status: int) -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.execute("INSERT INTO api_calls (ts, endpoint, status) VALUES (?, ?, ?)", (now, endpoint, status))
            conn.execute("DELETE FROM api_calls WHERE ts < ?", (now - 7 * 86400,))

    def count_api_calls(self, since: float) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM api_calls WHERE ts >= ?", (int(since),)).fetchone()[0]
