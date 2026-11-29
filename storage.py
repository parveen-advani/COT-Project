"""Telemetry history, the desired/reported twin, and alert transitions."""

import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

DEVICE = "lab-node-01"
INTERVAL = 2
STALE = 6
SCENARIOS = ("normal", "heat", "humidity", "offline")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def number(value, low, high):
    return type(value) in (float, int) and low <= value <= high and math.isfinite(value)


def check_limits(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    temp, rh = data.get("temperature_limit"), data.get("humidity_limit")
    if not number(temp, 15, 45) or not number(rh, 30, 95):
        raise ValueError("Use 15–45 °C for temperature and 30–95% for humidity")
    return float(temp), float(rh)


class Store:
    def __init__(self, database):
        self.db = sqlite3.connect(database, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.scenario = "normal"
        self.started = time.monotonic()
        self.last_arrival = None
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
                temperature REAL NOT NULL, humidity REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                opened_at TEXT NOT NULL, closed_at TEXT, message TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_per_kind
                ON alerts(kind) WHERE status='open';
            CREATE INDEX IF NOT EXISTS recently_resolved
                ON alerts(closed_at DESC, id DESC) WHERE status='resolved';
            CREATE TABLE IF NOT EXISTS twin (
                side TEXT PRIMARY KEY, temperature_limit REAL NOT NULL,
                humidity_limit REAL NOT NULL, version INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO twin VALUES ('desired', 30.0, 70.0, 1);
        """)

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            yield self.db

    def _twin(self, side):
        row = self.db.execute(
            "SELECT temperature_limit, humidity_limit, version FROM twin WHERE side=?", (side,)
        ).fetchone()
        return dict(row) if row is not None else None

    def desired(self):
        with self.lock:
            return self._twin("desired")

    def change_desired(self, change):
        temp, rh = check_limits(change)
        with self.transaction() as db:
            db.execute("""UPDATE twin SET temperature_limit=?, humidity_limit=?, version=version+1
                          WHERE side='desired' AND (temperature_limit!=? OR humidity_limit!=?)""",
                       (temp, rh, temp, rh))

    def report(self, config):
        try:
            temp, rh = check_limits(config)
        except ValueError:
            return
        version = config.get("version")
        if type(version) is not int:
            return
        with self.transaction() as db:
            desired = self._twin("desired")
            if (temp, rh, version) != (desired["temperature_limit"], desired["humidity_limit"], desired["version"]):
                return
            db.execute("INSERT OR REPLACE INTO twin VALUES ('reported',?,?,?)", (temp, rh, version))

    def scenario_name(self):
        with self.lock:
            return self.scenario

    def set_scenario(self, scenario):
        if scenario not in SCENARIOS:
            raise ValueError("Choose normal, heat, humidity or offline")
        with self.lock:
            self.scenario = scenario

    def _open(self, kind, message, timestamp):
        self.db.execute("""INSERT OR IGNORE INTO alerts (kind,status,opened_at,message)
                           VALUES (?,'open',?,?)""", (kind, timestamp, message))

    def _resolve(self, kind, timestamp):
        self.db.execute("""UPDATE alerts SET status='resolved',closed_at=?
                           WHERE kind=? AND status='open'""", (timestamp, kind))

    def _threshold(self, kind, value, limit, margin, unit, timestamp):
        if value >= limit:
            self._open(kind, f"{value:g}{unit} reached the {limit:g}{unit} limit.", timestamp)
        elif value <= limit - margin:
            self._resolve(kind, timestamp)

    def record(self, data):
        temp, rh = data.get("temperature"), data.get("humidity")
        if data.get("device_id") != DEVICE or not number(temp, -50, 100) or not number(rh, 0, 100):
            return
        timestamp = utc_now()  # Gateway arrival time avoids remote device-clock skew.
        with self.transaction() as db:
            db.execute("INSERT INTO readings(timestamp,temperature,humidity) VALUES (?,?,?)",
                       (timestamp, temp, rh))
            self.last_arrival = time.monotonic()
            self._resolve("offline", timestamp)
            config = self._twin("reported")
            if config:
                self._threshold("heat", temp, config["temperature_limit"], 1, " °C", timestamp)
                self._threshold("humidity", rh, config["humidity_limit"], 3, "% RH", timestamp)

    def check_silence(self):
        with self.transaction():
            ref = self.last_arrival if self.last_arrival is not None else self.started
            if time.monotonic() - ref >= STALE:
                self._open("offline", f"No telemetry for {STALE} seconds.", utc_now())

    def snapshot(self):
        with self.lock:
            history = [dict(row) for row in self.db.execute(
                "SELECT * FROM readings ORDER BY id DESC LIMIT 90"
            )][::-1]
            latest = history[-1] if history else None
            online = self.last_arrival is not None and time.monotonic() - self.last_arrival < STALE
            open_alerts = [dict(row) for row in self.db.execute(
                "SELECT * FROM alerts WHERE status='open' ORDER BY id DESC"
            )]
            recent_resolved = [dict(row) for row in self.db.execute(
                "SELECT * FROM alerts WHERE status='resolved' ORDER BY closed_at DESC, id DESC LIMIT 60"
            )]
            return {
                "scenario": self.scenario,
                "device": {"id": DEVICE, "online": online, "last_seen": latest["timestamp"] if latest else None},
                "latest": latest, "history": history, "alerts": open_alerts + recent_resolved,
                "twin": {"desired": self._twin("desired"), "reported": self._twin("reported")},
                "stats": {"samples": self.db.execute("SELECT COUNT(*) FROM readings").fetchone()[0],
                          "open_alerts": len(open_alerts)},
                "interval_seconds": INTERVAL, "stale_seconds": STALE,
            }

    def export_batches(self):
        # Readings are append-only. A fixed ID range excludes later inserts
        # while short reads let the collector and dashboard use the same store.
        with self.lock:
            first_id, last_id = self.db.execute(
                "SELECT (SELECT MIN(id) FROM readings), (SELECT MAX(id) FROM readings)"
            ).fetchone()
        while first_id is not None and first_id <= last_id:
            with self.lock:
                rows = self.db.execute(
                    """SELECT id,timestamp,temperature,humidity FROM readings
                       WHERE id BETWEEN ? AND ? ORDER BY id LIMIT 512""",
                    (first_id, last_id),
                ).fetchall()
            if not rows:
                return
            yield rows
            first_id = rows[-1]["id"] + 1

    def export_rows(self):
        return [row for batch in self.export_batches() for row in batch]

    def close(self):
        with self.lock:
            self.db.close()
