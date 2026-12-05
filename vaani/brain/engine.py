"""Deterministic engine: typed plan -> parameterised SQL -> facts.

The language model never computes a number. Every value in an answer is produced
here and recorded in `facts`; the narrator guard checks answers against them.
"""
import datetime as dt
import math

from ..signals import MINMAX, SIGNALS, USABLE_KWH, unit, vss
from .slots import now

# Causal graph used for "why" questions (edges = physically plausible influence).
CAUSAL = {
    "cell_temp_max_c": ["coolant_temp_c", "pack_a", "ambient_c"],
    "coolant_temp_c": ["pump_current_a", "ambient_c"],
    "pack_a": ["charge_kw", "power_kw"],
    "power_kw": ["speed_kph", "heater_kw"],
    "pump_current_a": [],
    "charge_kw": [],
    "heater_kw": ["ambient_c"],
    "ambient_c": [],
    "speed_kph": [],
}
WHY_SIGNALS = ["cell_temp_max_c", "coolant_temp_c", "pump_current_a", "charge_kw", "pack_a", "power_kw",
               "ambient_c", "heater_kw", "speed_kph", "soc_pct"]
METRIC_NAMES = {"cell_max": "peak cell temp (degC)", "coolant_max": "peak coolant temp (degC)",
                "pump_avg": "pump current (A)", "drive_kw": "avg drive power (kW)",
                "adas_disengage": "ADAS disengagements", "harsh_brake": "harsh brakes"}
OPS = ["range_trend", "efficiency_drop", "events", "before_event", "compare_road", "stat", "trend", "anomalies",
       "trips", "charging", "latest", "search", "safety", "unsupported"]


def r1(x):
    return None if x is None else round(float(x), 1)


def r0(x):
    return None if x is None else int(round(float(x)))


class Result(dict):
    pass


class Engine:
    def __init__(self, store):
        self.s = store
        self.sql_log = []

    def _q(self, sql, params=()):
        self.sql_log.append(" ".join(sql.split()))
        return self.s.q(sql, list(params))

    def _eq(self, sql, params=()):
        self.sql_log.append(" ".join(sql.split()))
        return self.s.eq(sql, tuple(params))

    def run(self, plan):
        self.sql_log = []
        op = plan.get("op")
        start, end, label = plan.get("start"), plan.get("end"), plan.get("period_label")
        fn = getattr(self, "op_" + op, None) if op in OPS else None
        if fn is None:
            res = self.op_unsupported(plan, start, end)
        else:
            res = fn(plan, start, end)
        res.setdefault("facts", {})
        res["op"] = op
        res["period_label"] = res.get("period_label") or label
        res["sql"] = list(self.sql_log)
        return res

    # ------------------------------------------------------------------ helpers
    def _drive_stats(self, start, end):
        rows = self._q("""SELECT road_type, count(*) AS n, sum(km) AS km, sum(kwh) AS kwh, sum(heater_kwh) AS heater_kwh,
                     sum(ambient_avg * km) AS amb_km, sum(avg_speed * km) AS spd_km,
                     sum(epoch(end_ts) - epoch(start_ts)) AS secs, list(trip_id) AS ids
              FROM trips WHERE kind = 'drive' AND km > 0.5 AND start_ts >= ? AND start_ts < ? GROUP BY road_type""",
                       [start, end])
        out = {"n": 0, "km": 0.0, "kwh": 0.0, "heater_kwh": 0.0, "amb_km": 0.0, "secs": 0.0, "ids": [], "road": {}}
        for r in rows:
            out["road"][r["road_type"]] = r
            for k in ("n", "km", "kwh", "heater_kwh", "amb_km", "secs"):
                out[k] += r[k] or 0
            out["ids"] += list(r["ids"])
        if out["km"] > 0:
            out["whkm"] = out["kwh"] * 1000 / out["km"]
            out["heater_whkm"] = out["heater_kwh"] * 1000 / out["km"]
            out["amb"] = out["amb_km"] / out["km"]
            out["heater_kw"] = out["heater_kwh"] / (out["secs"] / 3600) if out["secs"] else 0
            for rt in ("city", "highway"):
                r = out["road"].get(rt)
                out[rt + "_share_km"] = (r["km"] / out["km"]) if r else 0.0
                out[rt + "_whkm"] = (r["kwh"] * 1000 / r["km"]) if r and r["km"] else None
                out[rt + "_n"] = r["n"] if r else 0
        return out

    def _events(self, type_, start, end, limit=50):
        sql = "SELECT event_id, ts, type, severity, source, trip_id, code, detail FROM events WHERE ts >= ? AND ts < ?"
        params = [start.isoformat(sep=" "), end.isoformat(sep=" ")]
        if type_:
            sql += " AND type = ?"
            params.append(type_)
        else:
            sql += " AND type IN ('adas_disengage','overtemp_warning','dtc','log_warning','harsh_brake')"
        sql += " ORDER BY ts LIMIT ?"
        params.append(limit)
        return self._eq(sql, params)

    # ---------------------------------------------------------------------- ops
    def op_range_trend(self, plan, start, end):
        span = end - start
        now_ = self._drive_stats(start, end)
        prev = self._drive_stats(start - span, start)
        if not now_.get("whkm") or not prev.get("whkm"):
            return Result(ok=False, reason="not enough driving in one of the windows")
        rng_now, rng_prev = USABLE_KWH * 1000 / now_["whkm"], USABLE_KWH * 1000 / prev["whkm"]
        d_whkm = now_["whkm"] - prev["whkm"]
        heater = now_["heater_whkm"] - prev["heater_whkm"]
        mix = 0.0
        if prev.get("city_whkm") and prev.get("highway_whkm"):
            mix = (now_["city_share_km"] - prev["city_share_km"]) * (prev["city_whkm"] - prev["highway_whkm"])
        other = d_whkm - heater - mix
        contrib = sorted([("cabin heater", heater), ("trip mix (city vs highway)", mix),
                          ("cold battery and other losses", other)], key=lambda c: -abs(c[1]))
        facts = {
            "range_now_km": r0(rng_now), "range_prev_km": r0(rng_prev),
            "range_change_pct": r0((rng_now / rng_prev - 1) * 100),
            "whkm_now": r0(now_["whkm"]), "whkm_prev": r0(prev["whkm"]),
            "ambient_now_c": r0(now_["amb"]), "ambient_prev_c": r0(prev["amb"]),
            "heater_kw_now": r1(now_["heater_kw"]), "heater_kw_prev": r1(prev["heater_kw"]),
            "heater_whkm_delta": r0(heater), "mix_whkm_delta": r0(mix), "other_whkm_delta": r0(other),
            "city_trips_now": now_.get("city_n", 0), "trips_now": now_["n"],
            "city_trips_prev": prev.get("city_n", 0), "trips_prev": prev["n"],
            "window_days": span.days,
        }
        for i, (name, v) in enumerate(contrib):
            facts[f"cause{i + 1}"] = name
            facts[f"cause{i + 1}_whkm"] = r0(v)
            facts[f"cause{i + 1}_share_pct"] = r0(100 * v / d_whkm) if d_whkm else 0
        return Result(ok=True, facts=facts, cites={"trips": now_["ids"][-12:]},
                      chart=self._daily_whkm(start - span, end))

    def _daily_whkm(self, start, end):
        rows = self._q("""SELECT CAST(start_ts AS DATE) AS d, sum(kwh) * 1000 / sum(km) AS whkm FROM trips
              WHERE kind = 'drive' AND km > 0.5 AND start_ts >= ? AND start_ts < ? GROUP BY 1 ORDER BY 1""",
                       [start, end])
        return {"label": "Wh/km per day", "x": [str(r["d"]) for r in rows], "y": [r1(r["whkm"]) for r in rows]}

    def op_efficiency_drop(self, plan, start, end):
        rows = self._q("""SELECT CAST(start_ts AS DATE) AS d, sum(km) AS km, sum(kwh) * 1000 / sum(km) AS whkm,
                     sum(ambient_avg * km) / sum(km) AS amb, sum(heater_kwh) * 1000 / sum(km) AS heater_whkm,
                     sum(CASE WHEN road_type = 'highway' THEN km ELSE 0 END) / sum(km) AS hwy_share, list(trip_id) AS ids
              FROM trips WHERE kind = 'drive' AND km > 0.5 AND start_ts >= ? AND start_ts < ?
              GROUP BY 1 ORDER BY 1""", [start, end])
        if len(rows) < 2:
            return Result(ok=False, reason="need at least two days of driving")
        best = None
        for a, b in zip(rows, rows[1:]):
            d = b["whkm"] - a["whkm"]
            if best is None or d > best[0]:
                best = (d, a, b)
        d, a, b = best
        facts = {"drop_date": b["d"].strftime("%a %d %b"), "prev_date": a["d"].strftime("%a %d %b"),
                 "whkm_before": r0(a["whkm"]), "whkm_after": r0(b["whkm"]), "whkm_jump": r0(d),
                 "efficiency_change_pct": r0((a["whkm"] / b["whkm"] - 1) * 100),
                 "ambient_before_c": r0(a["amb"]), "ambient_after_c": r0(b["amb"]),
                 "heater_whkm_before": r0(a["heater_whkm"]), "heater_whkm_after": r0(b["heater_whkm"]),
                 "hwy_share_before_pct": r0(100 * a["hwy_share"]), "hwy_share_after_pct": r0(100 * b["hwy_share"])}
        return Result(ok=True, facts=facts, cites={"trips": list(b["ids"])},
                      chart={"label": "Wh/km per day", "x": [str(r["d"]) for r in rows],
                             "y": [r1(r["whkm"]) for r in rows]})

    def op_events(self, plan, start, end):
        et = plan.get("event_type")
        evs = self._events(et, start, end)
        by = {}
        for e in evs:
            k = e["code"] or e["type"]
            by[k] = by.get(k, 0) + 1
        facts = {"count": len(evs), "event_type": et or "all warnings"}
        for i, (k, v) in enumerate(sorted(by.items(), key=lambda x: -x[1])[:4]):
            facts[f"group{i + 1}"] = k
            facts[f"group{i + 1}_n"] = v
        table = [{"time": e["ts"][5:16], "type": e["type"], "detail": e["detail"], "trip": e["trip_id"],
                  "event_id": e["event_id"]} for e in evs]
        return Result(ok=True, facts=facts, table=table, cites={"events": [e["event_id"] for e in evs][:20]})

    def op_before_event(self, plan, start, end):
        et = plan.get("event_type") or "overtemp_warning"
        evs = self._eq("SELECT event_id, ts, detail, trip_id FROM events WHERE type = ? AND ts >= ? AND ts < ? "
                       "ORDER BY ts DESC LIMIT 1", (et, start.isoformat(sep=" "), end.isoformat(sep=" ")))
        if not evs:
            return Result(ok=False, reason=f"no {et.replace('_', ' ')} found in {plan.get('period_label')}")
        ev = evs[0]
        t = dt.datetime.fromisoformat(ev["ts"])
        w0 = t - dt.timedelta(minutes=10)
        cols = ", ".join(f"avg({k}) AS {k}" for k in WHY_SIGNALS)
        win = self._q(f"SELECT {cols}, max(cell_temp_max_c_max) AS cell_peak FROM signals_1hz WHERE ts >= ? AND ts <= ?",
                      [w0, t])[0]
        first = self._q(f"SELECT {cols} FROM signals_1hz WHERE ts >= ? AND ts < ?", [w0, w0 + dt.timedelta(minutes=1)])[0]
        charging = (win.get("charge_kw") or 0) > 1
        ctx = "charge_kw > 1" if charging else "speed_kph > 5"
        stats = ", ".join(f"avg({k}) AS {k}_m, stddev_samp({k}) AS {k}_s" for k in WHY_SIGNALS)
        base = self._q(f"SELECT {stats}, count(*) AS n FROM signals_1hz WHERE ts >= ? AND ts < ? AND {ctx}",
                       [t - dt.timedelta(days=14), w0])[0]
        z = {}
        for k in WHY_SIGNALS:
            m, s = base.get(k + "_m"), base.get(k + "_s")
            if win.get(k) is None or m is None:
                continue
            z[k] = (win[k] - m) / max(s or 0, 1e-3 + 0.02 * abs(m))
        dev = {k for k, v in z.items() if abs(v) >= 2.0}
        # walk the causal graph from the alarmed signal back to deviating roots
        chain, seen = [], set()

        def walk(k):
            for p in CAUSAL.get(k, []):
                if p in dev and p not in seen:
                    seen.add(p)
                    walk(p)
                    chain.append(p)
        walk("cell_temp_max_c")
        roots = [k for k in chain if not any(p in dev for p in CAUSAL.get(k, []))]
        ctx_ev = self._eq("SELECT event_id, ts, type, code, detail FROM events WHERE ts >= ? AND ts < ? AND "
                          "type IN ('dtc','log_warning') ORDER BY ts", ((t - dt.timedelta(days=3)).isoformat(sep=" "),
                                                                        t.isoformat(sep=" ")))
        facts = {"event_time": t.strftime("%a %d %b %H:%M"), "event_detail": ev["detail"],
                 "context": "DC fast charging" if charging else "driving",
                 "cell_peak_c": r1(win["cell_peak"]),
                 "cell_start_c": r1(first["cell_temp_max_c"]),
                 "pump_a_window": r1(win["pump_current_a"]), "pump_a_baseline": r1(base["pump_current_a_m"]),
                 "coolant_c_window": r1(win["coolant_temp_c"]), "coolant_c_baseline": r1(base["coolant_temp_c_m"]),
                 "charge_kw_window": r0(win["charge_kw"]), "charge_kw_baseline": r0(base["charge_kw_m"]),
                 "ambient_c_window": r0(win["ambient_c"]),
                 "root_cause": roots[0] if roots else (chain[0] if chain else None),
                 "chain": " -> ".join(chain + ["cell_temp_max_c"]) if chain else None,
                 "baseline_samples": base["n"]}
        for i, e in enumerate(ctx_ev[:3]):
            facts[f"prior{i + 1}"] = f"{e['ts'][5:16]} {e['detail']}"
        if ev["trip_id"] is not None:
            st = self._q("SELECT s.ts, s.cell_temp_max_c FROM signals_1hz s WHERE s.trip_id = ? ORDER BY s.ts LIMIT 1",
                         [ev["trip_id"]])
            if st:
                facts["session_start"] = st[0]["ts"].strftime("%H:%M")
                facts["cell_session_start_c"] = r1(st[0]["cell_temp_max_c"])
                facts["minutes_to_warning"] = r0((t - st[0]["ts"]).total_seconds() / 60)
        dtcs = [e for e in ctx_ev if e["type"] == "dtc"]
        if dtcs:
            facts["prior_dtc"] = dtcs[0]["code"]
            facts["prior_dtc_time"] = dt.datetime.fromisoformat(dtcs[0]["ts"]).strftime("%a %d %b %H:%M")
        series = self._q("""SELECT ts, cell_temp_max_c, pump_current_a, coolant_temp_c, charge_kw FROM signals_1hz
                     WHERE ts >= ? AND ts <= ? ORDER BY ts""", [t - dt.timedelta(minutes=30), t + dt.timedelta(minutes=5)])
        chart = {"label": "cell temp (degC) / pump current x10 (A)", "x": [str(r["ts"])[11:16] for r in series[::30]],
                 "y": [r1(r["cell_temp_max_c"]) for r in series[::30]],
                 "y2": [r1(10 * r["pump_current_a"]) for r in series[::30]]}
        return Result(ok=True, facts=facts, z={k: r1(v) for k, v in z.items()}, chart=chart,
                      cites={"events": [ev["event_id"]] + [e["event_id"] for e in ctx_ev[:3]],
                             "trips": [ev["trip_id"]], "snapshot": ev["event_id"]})

    def op_compare_road(self, plan, start, end):
        st = self._drive_stats(start, end)
        if not st.get("city_whkm") or not st.get("highway_whkm"):
            return Result(ok=False, reason="need both city and highway trips in the window")
        c, h = st["road"]["city"], st["road"]["highway"]
        facts = {"city_whkm": r0(st["city_whkm"]), "highway_whkm": r0(st["highway_whkm"]),
                 "city_vs_highway_pct": r0((st["city_whkm"] / st["highway_whkm"] - 1) * 100),
                 "city_trips": c["n"], "highway_trips": h["n"], "city_km": r0(c["km"]), "highway_km": r0(h["km"]),
                 "city_kwh": r1(c["kwh"]), "highway_kwh": r1(h["kwh"]),
                 "city_speed": r0(c["spd_km"] / c["km"]), "highway_speed": r0(h["spd_km"] / h["km"])}
        return Result(ok=True, facts=facts, cites={"trips": st["ids"][-12:]})

    def op_stat(self, plan, start, end):
        k = plan.get("signal") or "speed_kph"
        agg = plan.get("agg") or "avg"
        col = k
        if agg == "max" and k in MINMAX:
            col = k + "_max"
        if agg == "min" and k in MINMAX:
            col = k + "_min"
        fn = {"avg": "avg", "max": "max", "min": "min", "sum": "sum"}[agg]
        where = "s.ts >= ? AND s.ts < ?"
        params = [start, end]
        join = ""
        if plan.get("road_type") or k == "speed_kph":
            join = "JOIN trips t ON s.trip_id = t.trip_id"
            where += " AND t.kind = 'drive'"
            if plan.get("road_type"):
                where += " AND t.road_type = ?"
                params.append(plan["road_type"])
        if agg == "sum" and k in ("power_kw", "heater_kw", "charge_kw"):
            sql = f"SELECT sum({col}) / 3600.0 AS v, count(*) AS n FROM signals_1hz s {join} WHERE {where}"
        else:
            sql = f"SELECT {fn}({col}) AS v, count(*) AS n FROM signals_1hz s {join} WHERE {where}"
        r = self._q(sql, params)[0]
        if not r["n"] or r["v"] is None:
            return Result(ok=False, reason=f"no data for {plan.get('period_label')}")
        facts = {"signal": k, "vss": vss(k), "agg": agg, "value": r1(r["v"]),
                 "unit": "kWh" if agg == "sum" and k.endswith("_kw") else unit(k), "samples": r["n"]}
        if agg in ("max", "min"):
            order = "DESC" if agg == "max" else "ASC"
            at = self._q(f"SELECT s.ts, s.trip_id FROM signals_1hz s {join} WHERE {where} AND {col} IS NOT NULL "
                         f"ORDER BY {col} {order} LIMIT 1", params)[0]
            facts["at"] = at["ts"].strftime("%a %d %b %H:%M")
            return Result(ok=True, facts=facts, cites={"trips": [at["trip_id"]]})
        return Result(ok=True, facts=facts)

    def op_trend(self, plan, start, end):
        k = plan.get("signal") or "cell_temp_max_c"
        agg = plan.get("agg") or ("max" if k in ("cell_temp_max_c", "coolant_temp_c") else "avg")
        col = k + "_max" if agg == "max" and k in MINMAX else k
        fn = "max" if agg == "max" else "avg"
        where = "ts >= ? AND ts < ?"
        if k in ("pump_current_a", "speed_kph", "heater_kw"):
            where += " AND speed_kph > 5"
        rows = self._q(f"SELECT CAST(ts AS DATE) AS d, {fn}({col}) AS v FROM signals_1hz WHERE {where} GROUP BY 1 ORDER BY 1",
                       [start, end])
        if len(rows) < 3:
            return Result(ok=False, reason="need at least 3 days of data")
        n = len(rows)
        xs = list(range(n))
        ys = [r["v"] for r in rows]
        mx, my = sum(xs) / n, sum(ys) / n
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        facts = {"signal": k, "agg": agg, "unit": unit(k), "first_value": r1(ys[0]), "last_value": r1(ys[-1]),
                 "first_day": rows[0]["d"].strftime("%d %b"), "last_day": rows[-1]["d"].strftime("%d %b"),
                 "slope_per_day": round(slope, 2), "days": n,
                 "direction": "rising" if slope > 0.02 * max(abs(my), 1) / 7 else
                 ("falling" if slope < -0.02 * max(abs(my), 1) / 7 else "flat")}
        return Result(ok=True, facts=facts,
                      chart={"label": f"daily {agg} {k}", "x": [str(r["d"]) for r in rows], "y": [r1(v) for v in ys]})

    def op_anomalies(self, plan, start, end):
        base0 = start - dt.timedelta(days=21)
        daily = self._q("""SELECT CAST(ts AS DATE) AS d, max(cell_temp_max_c_max) AS cell_max, max(coolant_temp_c) AS coolant_max,
                      avg(CASE WHEN speed_kph > 5 THEN pump_current_a END) AS pump_avg,
                      avg(CASE WHEN speed_kph > 5 THEN power_kw END) AS drive_kw
                      FROM signals_1hz WHERE ts >= ? AND ts < ? GROUP BY 1 ORDER BY 1""", [base0, end])
        evd = self._eq("""SELECT substr(ts, 1, 10) AS d, type, count(*) AS n FROM events WHERE ts >= ? AND ts < ?
                      AND type IN ('adas_disengage', 'harsh_brake') GROUP BY 1, 2""",
                       (base0.isoformat(sep=" "), end.isoformat(sep=" ")))
        counts = {}
        for e in evd:
            counts.setdefault(e["d"], {})[e["type"]] = e["n"]
        for r in daily:
            c = counts.get(str(r["d"]), {})
            r["adas_disengage"] = c.get("adas_disengage", 0)
            r["harsh_brake"] = c.get("harsh_brake", 0)
        metrics = ["cell_max", "coolant_max", "pump_avg", "drive_kw", "adas_disengage", "harsh_brake"]
        base = [r for r in daily if r["d"] < start.date()]
        cur = [r for r in daily if r["d"] >= start.date()]
        found = []
        for mname in metrics:
            vals = [r[mname] for r in base if r[mname] is not None]
            if len(vals) < 5:
                continue
            m = sum(vals) / len(vals)
            sd = math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))
            for r in cur:
                v = r[mname]
                if v is None:
                    continue
                zz = (v - m) / max(sd, 1e-3 + 0.05 * abs(m))
                if abs(zz) >= 3:
                    found.append({"day": r["d"].strftime("%a %d %b"), "metric": mname, "value": r1(v),
                                  "baseline": r1(m), "z": r1(zz)})
        found.sort(key=lambda f: -abs(f["z"]))
        worst = {}                                   # one line per metric: worst day + how many days flagged
        for f in found:
            w = worst.setdefault(f["metric"], dict(f, days=0))
            w["days"] += 1
        top = sorted(worst.values(), key=lambda f: -abs(f["z"]))
        facts = {"anomaly_count": len(found), "metrics_flagged": len(top), "days_checked": len(cur)}
        for i, f in enumerate(top[:4]):
            facts[f"a{i + 1}"] = (f"{METRIC_NAMES.get(f['metric'], f['metric'])} {f['value']} vs usual {f['baseline']} "
                                  f"on {f['day']} (z={f['z']}, {f['days']} day{'s' if f['days'] > 1 else ''} flagged)")
        return Result(ok=True, facts=facts, table=found[:12])

    def op_trips(self, plan, start, end):
        rows = self._q("""SELECT trip_id, start_ts, road_type, km, wh_per_km, avg_speed, (epoch(end_ts) - epoch(start_ts)) / 60 AS mins
                     FROM trips WHERE kind = 'drive' AND start_ts >= ? AND start_ts < ? ORDER BY start_ts""", [start, end])
        if not rows:
            return Result(ok=False, reason=f"no trips in {plan.get('period_label')}")
        km = sum(r["km"] for r in rows)
        kwh = sum((r["wh_per_km"] or 0) * r["km"] / 1000 for r in rows)
        facts = {"trips": len(rows), "km": r1(km), "kwh": r1(kwh), "whkm": r0(kwh * 1000 / km) if km else None,
                 "minutes": r0(sum(r["mins"] for r in rows))}
        table = [{"trip": r["trip_id"], "start": r["start_ts"].strftime("%a %d %b %H:%M"), "road": r["road_type"],
                  "km": r1(r["km"]), "Wh/km": r0(r["wh_per_km"]), "min": r0(r["mins"])} for r in rows]
        return Result(ok=True, facts=facts, table=table, cites={"trips": [r["trip_id"] for r in rows]})

    def op_charging(self, plan, start, end):
        rows = self._q("""SELECT trip_id, start_ts, charge_kwh, peak_charge_kw, max_cell_temp, soc_start, soc_end
                     FROM trips WHERE kind = 'charge' AND start_ts >= ? AND start_ts < ? ORDER BY start_ts""", [start, end])
        if not rows:
            return Result(ok=False, reason=f"no charging sessions in {plan.get('period_label')}")
        dc = [r for r in rows if r["peak_charge_kw"] > 50]
        hot = max(rows, key=lambda r: r["max_cell_temp"])
        facts = {"sessions": len(rows), "dc_sessions": len(dc), "kwh": r1(sum(r["charge_kwh"] for r in rows)),
                 "hottest_session": hot["start_ts"].strftime("%a %d %b %H:%M"), "hottest_cell_c": r1(hot["max_cell_temp"]),
                 "hottest_peak_kw": r0(hot["peak_charge_kw"])}
        table = [{"trip": r["trip_id"], "start": r["start_ts"].strftime("%a %d %b %H:%M"), "kWh": r1(r["charge_kwh"]),
                  "peak kW": r0(r["peak_charge_kw"]), "max cell degC": r1(r["max_cell_temp"]),
                  "SoC": f"{r0(r['soc_start'])}->{r0(r['soc_end'])}%"} for r in rows]
        return Result(ok=True, facts=facts, table=table, cites={"trips": [r["trip_id"] for r in rows]})

    def op_latest(self, plan, start, end):
        k = plan.get("signal") or "soc_pct"
        r = self._q(f"SELECT ts, {k} AS v FROM signals_1hz WHERE {k} IS NOT NULL ORDER BY ts DESC LIMIT 1")
        if not r:
            return Result(ok=False, reason="no data yet")
        return Result(ok=True, facts={"signal": k, "vss": vss(k), "value": r1(r[0]["v"]), "unit": unit(k),
                                      "at": r[0]["ts"].strftime("%a %d %b %H:%M")})

    def op_search(self, plan, start, end):
        text = (plan.get("text") or "").strip()
        terms = [w for w in "".join(c if c.isalnum() else " " for c in text.lower()).split() if len(w) > 2 and w not in
                 {"what", "when", "show", "the", "any", "did", "was", "were", "there", "about", "find", "with", "for", "events",
                  "event", "happened", "have", "has", "all", "from", "and", "my", "car"}]
        if not terms:
            return Result(ok=False, reason="nothing to search for")
        match = " OR ".join(t + "*" for t in terms[:6])
        evs = self._eq("""SELECT e.event_id, e.ts, e.type, e.detail FROM events_fts f JOIN events e ON e.event_id = f.rowid
                      WHERE events_fts MATCH ? AND e.ts >= ? AND e.ts < ? ORDER BY rank LIMIT 20""",
                       (match, start.isoformat(sep=" "), end.isoformat(sep=" ")))
        table = [{"time": e["ts"][5:16], "type": e["type"], "detail": e["detail"], "event_id": e["event_id"]} for e in evs]
        return Result(ok=True, facts={"count": len(evs), "query": match}, table=table,
                      cites={"events": [e["event_id"] for e in evs]})

    def op_safety(self, plan, start, end):
        return Result(ok=True, facts={})

    def op_unsupported(self, plan, start, end):
        return Result(ok=False, reason="unsupported")
