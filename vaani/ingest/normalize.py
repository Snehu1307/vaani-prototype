"""Normaliser: decoded samples (any rate, any source) -> 1 Hz min/mean/max rows + events.

Same code runs for the live bus path (10 Hz CAN, 1 Hz VHAL, SOME/IP events) and
for the history backfill (1 Hz samples straight from the simulator).
"""
import collections
import datetime as dt

from ..signals import MINMAX, SIGNALS

HARSH_DECEL = 3.5          # m/s^2
RING_SECONDS = 600         # HOT tier: last 10 minutes
SNAPSHOT_TYPES = {"overtemp_warning", "dtc"}


class Normalizer:
    def __init__(self, store, flush_every=600):
        self.store = store
        self.flush_every = flush_every
        self.bucket_sec = None
        self.acc = {}
        self.last = {}                      # last known value per signal (sample-and-hold)
        self.rows = []
        self.ring = collections.deque(maxlen=RING_SECONDS)
        self.trip = None
        self.next_trip_id = self._max_trip_id() + 1
        self.prev_row = None
        self.warn_prev = 0.0
        self.counts = collections.Counter()

    def _max_trip_id(self):
        r = self.store.q("SELECT coalesce(max(trip_id), 0) AS m FROM trips")
        return int(r[0]["m"])

    # ---- session markers (ignition on/off, charger plug) -------------------
    def session_start(self, ts, kind):
        self._roll(ts)
        self.trip = {"trip_id": self.next_trip_id, "kind": "charge" if kind == "charge" else "drive",
                     "start_ts": ts, "rows": 0, "moving": 0, "fast": 0, "kwh": 0.0, "heater_kwh": 0.0,
                     "amb_sum": 0.0, "spd_sum": 0.0, "max_cell": -99.0, "charge_kwh": 0.0, "peak_charge": 0.0,
                     "odo0": None, "odo1": None, "soc0": None, "soc1": None}
        self.next_trip_id += 1
        self.counts["sessions"] += 1

    def session_end(self, ts):
        self._roll(ts + dt.timedelta(seconds=1))
        t = self.trip
        if t is None:
            return
        km = (t["odo1"] - t["odo0"]) if t["odo0"] is not None else 0.0
        road = None
        if t["kind"] == "drive":
            road = "highway" if t["moving"] and t["fast"] / t["moving"] >= 0.5 else "city"
        n = max(t["rows"], 1)
        self.store.add_trip({
            "trip_id": t["trip_id"], "kind": t["kind"], "road_type": road, "start_ts": t["start_ts"], "end_ts": ts,
            "km": round(km, 3), "kwh": round(t["kwh"], 4),
            "wh_per_km": round(t["kwh"] * 1000 / km, 2) if km > 0.5 else None,
            "avg_speed": round(t["spd_sum"] / n, 2), "ambient_avg": round(t["amb_sum"] / n, 2),
            "heater_kwh": round(t["heater_kwh"], 4), "max_cell_temp": round(t["max_cell"], 2),
            "charge_kwh": round(t["charge_kwh"], 3), "peak_charge_kw": round(t["peak_charge"], 1),
            "soc_start": t["soc0"], "soc_end": t["soc1"]})
        if t["kind"] == "charge" and t["peak_charge"] > 50:
            self.store.add_event(t["start_ts"], "fast_charge", "info", "CAN 0x120",
                                 f"DC fast charge {t['charge_kwh']:.1f} kWh, peak {t['peak_charge']:.0f} kW, "
                                 f"max cell temp {t['max_cell']:.1f} degC", t["trip_id"])
        self.trip = None
        self.flush()

    # ---- samples & events ---------------------------------------------------
    def feed(self, ts, values):
        sec = ts.replace(microsecond=0)
        if self.bucket_sec is not None and sec != self.bucket_sec:
            self._roll(sec)
        self.bucket_sec = sec
        for k, v in values.items():
            if v is None:
                continue
            a = self.acc.get(k)
            if a is None:
                self.acc[k] = [v, v, v, 1]
            else:
                a[0] += v; a[1] = min(a[1], v); a[2] = max(a[2], v); a[3] += 1
            self.last[k] = v
        self.counts["samples"] += 1

    def event(self, ts, type_, severity, source, detail, code=None):
        tid = self.trip["trip_id"] if self.trip else None
        eid = self.store.add_event(ts, type_, severity, source, detail, tid, code)
        self.counts["events"] += 1
        if type_ in SNAPSHOT_TYPES:
            self.store.add_snapshot(eid, list(self.ring))
        return eid

    def _roll(self, new_sec):
        if self.bucket_sec is None or not self.acc:
            self.bucket_sec = new_sec
            return
        row = {"ts": self.bucket_sec, "trip_id": self.trip["trip_id"] if self.trip else None}
        for k in SIGNALS:
            a = self.acc.get(k)
            if a is None:
                row[k] = self.last.get(k)
                if k in MINMAX:
                    row[k + "_min"] = row[k + "_max"] = row[k]
            else:
                row[k] = a[0] / a[3]
                if k in MINMAX:
                    row[k + "_min"], row[k + "_max"] = a[1], a[2]
        if row.get("power_kw") is None and row.get("pack_v") is not None and row.get("pack_a") is not None:
            row["power_kw"] = row["pack_v"] * row["pack_a"] / 1000.0
        self.acc = {}
        self._detect(row)
        self._trip_accumulate(row)
        self.rows.append(row)
        self.ring.append(row)
        self.prev_row = row
        if len(self.rows) >= self.flush_every:
            self.flush()
        self.bucket_sec = new_sec

    def _detect(self, row):
        p = self.prev_row
        if p is not None and p.get("speed_kph") is not None and row.get("speed_kph") is not None:
            gap = (row["ts"] - p["ts"]).total_seconds()
            if 0 < gap <= 1.5:
                decel = (p["speed_kph"] - row["speed_kph"]) / 3.6 / gap
                if decel > HARSH_DECEL and p["speed_kph"] > 10:
                    self.event(row["ts"], "harsh_brake", "info", "edge-detector",
                               f"Harsh braking {decel:.1f} m/s^2 from {p['speed_kph']:.0f} km/h")
        warn = self.last.get("warn_overtemp", 0.0) or 0.0
        if warn >= 0.5 and self.warn_prev < 0.5:
            self.event(row["ts"], "overtemp_warning", "warning", "CAN 0x101 BMS",
                       f"Battery over-temperature warning: max module {row.get('cell_temp_max_c_max', 0):.1f} degC "
                       f"(limit 55), charge power {row.get('charge_kw') or 0:.0f} kW", code="BMS_OVERTEMP")
        self.warn_prev = warn

    def _trip_accumulate(self, row):
        t = self.trip
        if t is None:
            return
        t["rows"] += 1
        spd = row.get("speed_kph") or 0.0
        if spd > 5:
            t["moving"] += 1
            if spd > 70:
                t["fast"] += 1
        pw = row.get("power_kw") or 0.0
        if t["kind"] == "drive":
            t["kwh"] += pw / 3600.0
        t["heater_kwh"] += (row.get("heater_kw") or 0.0) / 3600.0
        t["amb_sum"] += row.get("ambient_c") or 0.0
        t["spd_sum"] += spd
        t["max_cell"] = max(t["max_cell"], row.get("cell_temp_max_c_max") or row.get("cell_temp_max_c") or -99)
        ck = row.get("charge_kw") or 0.0
        t["charge_kwh"] += ck / 3600.0
        t["peak_charge"] = max(t["peak_charge"], ck)
        if row.get("odometer_km") is not None:
            t["odo0"] = row["odometer_km"] if t["odo0"] is None else t["odo0"]
            t["odo1"] = row["odometer_km"]
        if row.get("soc_pct") is not None:
            t["soc0"] = row["soc_pct"] if t["soc0"] is None else t["soc0"]
            t["soc1"] = row["soc_pct"]

    def flush(self):
        self.store.append_rows(self.rows)
        self.rows = []
        self.store.commit()
