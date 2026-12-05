"""Build 6 weeks of history: simulator -> (same normaliser as live) -> DuckDB + SQLite.

The transport is skipped (samples arrive at 1 Hz already decoded); everything
after decoding is the production code path.
    python -m vaani.ingest.backfill
"""
import os
import shutil
import sys
import time

from ..sim import scenario
from ..store import DATA_DIR, Store
from .normalize import Normalizer


class BackfillSink:
    def __init__(self, norm):
        self.n = norm
        self.info_logs = 0

    def session_start(self, ts, kind):
        self.n.session_start(ts, kind)

    def session_end(self, ts):
        self.n.session_end(ts)

    def sample(self, ts, values):
        self.n.feed(ts, values)

    def adas_event(self, ts, reason, speed):
        self.n.event(ts, "adas_disengage", "warning", "SOME/IP svc 0x1234 evt 0x8001",
                     f"ADAS lane-keeping disengaged: {reason} at {speed:.0f} km/h", code=reason)

    def log(self, ts, proc, level, msg):
        if level in ("WARNING", "ERROR"):
            self.n.event(ts, "log_warning", level.lower(), "QNX slog2", f"{proc}: {msg}", code=proc)
        else:
            self.info_logs += 1

    def dtc(self, ts, code, desc, status):
        self.n.event(ts, "dtc", "warning", "UDS 0x19 0x02 (read DTC by status)", f"{code} {desc} ({status})",
                     code=code)


def main(data_dir=DATA_DIR):
    if os.path.exists(data_dir):
        for f in ("vaani.duckdb", "vaani.duckdb.wal", "events.db", "events.db-wal", "events.db-shm", "truth.json"):
            p = os.path.join(data_dir, f)
            if os.path.exists(p):
                os.remove(p)
    os.makedirs(data_dir, exist_ok=True)
    t0 = time.time()
    store = Store(data_dir)
    norm = Normalizer(store, flush_every=5000)
    sink = BackfillSink(norm)
    truth = scenario.run(sink, progress=lambda d: print(f"  day {d + 1:2d}/42 done", file=sys.stderr)
                         if (d + 1) % 7 == 0 else None)
    norm.flush()
    store.db.execute("CHECKPOINT")
    scenario.save_truth(truth, os.path.join(data_dir, "truth.json"))
    rows = store.q("SELECT count(*) AS n, min(ts) AS a, max(ts) AS b FROM signals_1hz")[0]
    trips = store.q("SELECT kind, road_type, count(*) AS n FROM trips GROUP BY 1, 2 ORDER BY 1, 2")
    evs = store.eq("SELECT type, count(*) AS n FROM events GROUP BY type ORDER BY type")
    store.close()
    size = sum(os.path.getsize(os.path.join(data_dir, f)) for f in os.listdir(data_dir)
               if f.endswith((".duckdb", ".db", ".wal")))
    print(f"signals_1hz rows : {rows['n']:,}  ({rows['a']} -> {rows['b']})")
    for t in trips:
        print(f"trips            : {t['kind']:<6} {str(t['road_type']):<8} {t['n']}")
    for e in evs:
        print(f"events           : {e['type']:<16} {e['n']}")
    print(f"samples ingested : {norm.counts['samples']:,}   info log lines: {sink.info_logs}")
    print(f"store on flash   : {size / 1e6:.1f} MB   build time {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
