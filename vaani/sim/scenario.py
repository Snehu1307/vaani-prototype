"""Runs the 6-week scenario and pushes everything to a sink.

Sink protocol (both the backfill sink and the live bus emitter implement it):
  session_start(ts, kind) / session_end(ts)
  sample(ts, values)                      # values keyed by signal key (+ warn_overtemp)
  adas_event(ts, reason, speed_kph)       # SOME/IP ADAS service event
  log(ts, proc, level, msg)               # QNX slog2 line
  dtc(ts, code, desc, status)             # diagnostic event manager change
Ground truth is accumulated here, from the simulator's own raw samples, and is
what the evaluation compares VAANI's answers against.
"""
import collections
import datetime as dt
import json
import math

import numpy as np

from . import model as m

SIG_KEYS = ["speed_kph", "soc_pct", "pack_v", "pack_a", "power_kw", "cell_temp_max_c", "coolant_temp_c",
            "pump_current_a", "heater_kw", "ambient_c", "odometer_km", "charge_kw", "adas_engaged"]


class Truth:
    def __init__(self):
        self.trips = []
        self.events = []
        self.daily = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0, -1e9, 1e9]))

    def add_samples(self, ts, sig, dt_s):
        days = np.array([t.date().isoformat() for t in ts])
        for d in np.unique(days):
            mask = days == d
            for k in SIG_KEYS:
                v = sig[k][mask]
                a = self.daily[d][k]
                a[0] += float(v.sum()); a[1] += int(mask.sum())
                a[2] = max(a[2], float(v.max())); a[3] = min(a[3], float(v.min()))

    def to_json(self):
        daily = {d: {k: {"mean": a[0] / a[1], "max": a[2], "min": a[3], "n": a[1]} for k, a in ks.items()}
                 for d, ks in self.daily.items()}
        return {"start": m.START.isoformat(), "days": m.DAYS, "trips": self.trips, "events": self.events,
                "daily": daily}


def run(sink, days=None, dt_s=1.0, truth=None, progress=None):
    state = m.VehicleState()
    truth = truth or Truth()
    clock = m.START
    dem_active = set()
    warn_seen = False
    day_list = list(range(m.DAYS)) if days is None else list(days)
    if days is not None and day_list and day_list[0] > 0:
        clock = m.START + dt.timedelta(days=day_list[0])
    for day in day_list:
        plan = m.day_plan(day)
        date0 = m.START + dt.timedelta(days=day)
        sessions = list(plan)
        idx = 0
        while idx < len(sessions):
            kind, hour, dur_min, extra = sessions[idx]
            idx += 1
            t0 = max(date0 + dt.timedelta(hours=hour), clock + dt.timedelta(minutes=5)).replace(microsecond=0)
            gap = (t0 - clock).total_seconds()
            amb = m.ambient_at(t0)
            state.cell_t = amb + (state.cell_t - amb) * math.exp(-gap / 10800)
            state.cool_t = amb + (state.cool_t - amb) * math.exp(-gap / 7200)
            rng = m.day_rng(day, 100 + idx)
            if kind == "charge" and extra.get("ac"):
                res = m.simulate_session(state, "charge", t0, dur_min * 60, rng, dt_s, ac=True)
            elif kind == "charge":
                res = m.simulate_session(state, "charge", t0, dur_min * 60, rng, dt_s,
                                         charge_peak_kw=extra.get("peak", 120.0))
            else:
                res = m.simulate_session(state, kind, t0, dur_min * 60, rng, dt_s)
            ts, sig = res["ts"], res["signals"]
            # ---- DEM + logs at session start
            sink.session_start(ts[0], "charge" if kind == "charge" else "drive")
            pump0 = float(sig["pump_current_a"][0])
            if kind != "charge":
                lvl = "WARNING" if pump0 < 3.3 else "INFO"
                msg = (f"coolant pump self-test current {pump0:.2f} A (nominal 4.00 A)"
                       + (" - below threshold, flow degraded" if pump0 < 3.3 else ""))
                sink.log(ts[0], "thermal_mgr", lvl, msg)
                if lvl == "WARNING":
                    truth.events.append({"ts": ts[0].isoformat(), "type": "log_warning", "detail": msg})
            else:
                sink.log(ts[0], "chg_mgr", "INFO",
                         "AC session start, 7 kW" if extra.get("ac") else
                         f"DC session start, EVSE max {extra.get('peak', 120.0):.0f} kW, pack preconditioned to 32 C")
            for code, desc, status in m.dtc_status(ts[0]):
                if code not in dem_active:
                    dem_active.add(code)
                    sink.dtc(ts[0], code, desc, status)
                    truth.events.append({"ts": ts[0].isoformat(), "type": "dtc", "code": code, "detail": desc})
            # ---- stream samples, interleaving discrete events in time order
            pending = [(t, "adas", (r, s)) for (t, r, s) in res["adas_disengage"]]
            pending.sort(key=lambda e: e[0])
            pi = 0
            warn = sig["warn_overtemp"]
            for i, t in enumerate(ts):
                values = {k: float(sig[k][i]) for k in SIG_KEYS}
                values["warn_overtemp"] = float(warn[i])
                sink.sample(t, values)
                while pi < len(pending) and pending[pi][0] <= t:
                    _, _, (reason, spd) = pending[pi]
                    sink.adas_event(t, reason, spd)
                    pi += 1
                if warn[i] > 0.5 and not warn_seen:
                    warn_seen = True
                    cell = float(sig["cell_temp_max_c"][i])
                    sink.log(t, "bms_svc", "ERROR",
                             f"OVERTEMP module 7 {cell:.1f} C >= 55.0 C, requesting charge derate to 50 kW")
                    sink.dtc(t, "P0A7E", "Hybrid/EV battery pack over temperature", "confirmed")
                    dem_active.add("P0A7E")
                    truth.events.append({"ts": t.isoformat(), "type": "overtemp_warning", "cell": cell,
                                         "charge_kw": float(sig["charge_kw"][i]),
                                         "pump_a": float(sig["pump_current_a"][i]),
                                         "coolant_c": float(sig["coolant_temp_c"][i])})
                    truth.events.append({"ts": t.isoformat(), "type": "dtc", "code": "P0A7E",
                                         "detail": "Hybrid/EV battery pack over temperature"})
            sink.session_end(ts[-1])
            for (t, r, s) in res["adas_disengage"]:
                truth.events.append({"ts": t.isoformat(), "type": "adas_disengage", "reason": r, "speed": s})
            # ---- truth for this session
            km = float(sig["speed_kph"].sum() * dt_s / 3600.0)
            kwh = float(sig["power_kw"].sum() * dt_s / 3600.0) if kind != "charge" else 0.0
            truth.trips.append({
                "start": ts[0].isoformat(), "end": ts[-1].isoformat(), "kind": kind if kind != "charge" else
                ("ac_charge" if extra.get("ac") else "dc_charge"), "km": km, "kwh": kwh,
                "heater_kwh": float(sig["heater_kw"].sum() * dt_s / 3600.0),
                "ambient": float(sig["ambient_c"].mean()), "avg_speed": float(sig["speed_kph"].mean()),
                "max_cell": float(sig["cell_temp_max_c"].max()),
                "charge_kwh": float(sig["charge_kw"].sum() * dt_s / 3600.0),
                "peak_charge": float(sig["charge_kw"].max()),
                "adas_disengagements": len(res["adas_disengage"])})
            truth.add_samples(ts, sig, dt_s)
            clock = ts[-1]
            # ---- overnight AC charging when SoC is low (decided after the day's last session)
            if idx == len(sessions) and kind != "charge" and state.soc < 55 and not extra.get("ac"):
                hours = (85 - state.soc) / 100 * m.PACK_KWH / 7.0
                sessions.append(("charge", 22.5, hours * 60, {"ac": True}))
        if progress:
            progress(day)
    return truth


def save_truth(truth, path):
    with open(path, "w") as f:
        json.dump(truth.to_json(), f)
