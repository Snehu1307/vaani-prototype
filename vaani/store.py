"""Local store: WARM = DuckDB (1 Hz signals + trip roll-ups), EVENTS = SQLite FTS5.

HOT (last 10 min, full rate) is an in-memory ring inside the normalizer; when an
event fires, the ring is frozen into the `snapshots` table.
"""
import datetime as dt
import os
import sqlite3
import threading

import duckdb
import numpy as np

from .signals import MINMAX, SIGNALS

DATA_DIR = os.environ.get("VAANI_DATA", os.path.join(os.path.dirname(__file__), "..", "data"))
RETENTION_DAYS = int(os.environ.get("VAANI_RETENTION_DAYS", "56"))   # 8 weeks


def signal_columns():
    cols = []
    for k in SIGNALS:
        cols.append(k)
        if k in MINMAX:
            cols += [k + "_min", k + "_max"]
    return cols


class Store:
    def __init__(self, data_dir=DATA_DIR, read_only=False):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.lock = threading.RLock()     # ingest thread and query threads share one connection
        self.db = duckdb.connect(os.path.join(data_dir, "vaani.duckdb"), read_only=read_only)
        if not read_only:
            self.db.execute("SET memory_limit='256MB'")
            self.db.execute("SET threads=1")
        self.ev = sqlite3.connect(os.path.join(data_dir, "events.db"), check_same_thread=False)
        if not read_only:
            self.ev.execute("PRAGMA journal_mode=WAL")      # power-loss safe appends
            self._init()

    def _init(self):
        cols = ", ".join(f"{c} REAL" for c in signal_columns())
        self.db.execute(f"CREATE TABLE IF NOT EXISTS signals_1hz (ts TIMESTAMP, trip_id INTEGER, {cols})")
        self.db.execute("""CREATE TABLE IF NOT EXISTS trips (
            trip_id INTEGER PRIMARY KEY, kind TEXT, road_type TEXT, start_ts TIMESTAMP, end_ts TIMESTAMP,
            km REAL, kwh REAL, wh_per_km REAL, avg_speed REAL, ambient_avg REAL, heater_kwh REAL,
            max_cell_temp REAL, charge_kwh REAL, peak_charge_kw REAL, soc_start REAL, soc_end REAL)""")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS snapshots (event_id INTEGER, ts TIMESTAMP, {cols})")
        self.ev.executescript("""
            CREATE TABLE IF NOT EXISTS events (
              event_id INTEGER PRIMARY KEY, ts TEXT, type TEXT, severity TEXT, source TEXT,
              trip_id INTEGER, code TEXT, detail TEXT);
            CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(detail, type, code, content='events',
              content_rowid='event_id');
            CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
              INSERT INTO events_fts(rowid, detail, type, code) VALUES (new.event_id, new.detail, new.type, new.code);
            END;
            CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
            CREATE INDEX IF NOT EXISTS events_type ON events(type, ts);
        """)

    # ---- writes -------------------------------------------------------------
    def _append_rows(self, rows):
        if not rows:
            return
        cols = ["ts", "trip_id"] + signal_columns()
        batch = {"ts": np.array([r["ts"] for r in rows], dtype="datetime64[us]")}
        for c in cols[1:]:
            batch[c] = np.array([np.nan if r.get(c) is None else r[c] for r in rows], dtype=float)
        # DuckDB scans the local dict-of-numpy-arrays directly (columnar insert, ~100x executemany)
        self.db.execute(f"INSERT INTO signals_1hz ({', '.join(cols)}) SELECT {', '.join(cols)} FROM batch")

    def _add_trip(self, t):
        cols = list(t.keys())
        self.db.execute(f"INSERT OR REPLACE INTO trips ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                        [t[c] for c in cols])

    def _add_event(self, ts, type_, severity, source, detail, trip_id=None, code=None):
        cur = self.ev.execute(
            "INSERT INTO events (ts, type, severity, source, trip_id, code, detail) VALUES (?,?,?,?,?,?,?)",
            (ts.isoformat(sep=" "), type_, severity, source, trip_id, code, detail))
        return cur.lastrowid

    def _add_snapshot(self, event_id, rows):
        cols = ["ts"] + signal_columns()
        ph = ", ".join("?" for _ in cols)
        self.db.executemany(f"INSERT INTO snapshots (event_id, {', '.join(cols)}) VALUES (?, {ph})",
                            [[event_id] + [r.get(c) for c in cols] for r in rows])

    def _commit(self):
        self.ev.commit()

    def _purge(self, now):
        cutoff = now - dt.timedelta(days=RETENTION_DAYS)
        self.db.execute("DELETE FROM signals_1hz WHERE ts < ?", [cutoff])
        self.db.execute("DELETE FROM trips WHERE end_ts < ?", [cutoff])
        self.ev.execute("DELETE FROM events WHERE ts < ?", (cutoff.isoformat(sep=" "),))
        self.ev.execute("INSERT INTO events_fts(events_fts) VALUES('rebuild')")
        self.ev.commit()

    # ---- reads --------------------------------------------------------------
    def _q(self, sql, params=None):
        cur = self.db.execute(sql, params or [])
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def _eq(self, sql, params=()):
        cur = self.ev.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def append_rows(self, rows):
        with self.lock:
            return self._append_rows(rows)

    def add_trip(self, t):
        with self.lock:
            return self._add_trip(t)

    def add_event(self, ts, type_, severity, source, detail, trip_id=None, code=None):
        with self.lock:
            return self._add_event(ts, type_, severity, source, detail, trip_id, code)

    def add_snapshot(self, event_id, rows):
        with self.lock:
            return self._add_snapshot(event_id, rows)

    def commit(self):
        with self.lock:
            return self._commit()

    def purge(self, now):
        with self.lock:
            return self._purge(now)

    def q(self, sql, params=None):
        with self.lock:
            return self._q(sql, params)

    def eq(self, sql, params=()):
        with self.lock:
            return self._eq(sql, params)

    def close(self):
        self.db.close()
        self.ev.close()
