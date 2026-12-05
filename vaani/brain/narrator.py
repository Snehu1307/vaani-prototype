"""Narrator + guard.

Templates turn engine facts into a short driver answer and a detailed engineer answer.
Optionally the SLM rephrases the driver answer; the guard rejects any rephrasing
containing a number that is not in the facts (then the template is used).
"""
import json
import re
import time

from ..signals import unit
from . import planner

NICE = {"cell_temp_max_c": "battery cell temperature", "coolant_temp_c": "coolant temperature",
        "pump_current_a": "coolant pump current", "charge_kw": "charging power", "pack_a": "pack current",
        "power_kw": "power draw", "ambient_c": "outside temperature", "heater_kw": "cabin heater power",
        "speed_kph": "speed", "soc_pct": "state of charge", "pack_v": "pack voltage", "odometer_km": "odometer",
        "adas_engaged": "lane-keeping engaged"}
U = {"km/h": " km/h", "%": "%", "V": " V", "A": " A", "kW": " kW", "degC": " °C", "km": " km", "bool": "", "kWh": " kWh"}
AGG = {"avg": "average", "max": "highest", "min": "lowest", "sum": "total"}
EVN = {"adas_disengage": "ADAS disengagement", "overtemp_warning": "battery over-temperature warning",
       "dtc": "diagnostic trouble code", "harsh_brake": "harsh braking event", "fast_charge": "DC fast-charge session",
       "log_warning": "log warning", "all warnings": "warning"}


def _u(k):
    return U.get(unit(k), "")


def template(res, plan, mode="driver"):
    op, f, per = res["op"], res.get("facts", {}), res.get("period_label") or ""
    if op == "safety":
        return ("I can't judge whether it is safe to drive. Follow the warning shown on the instrument cluster and "
                "contact service. I can show you the data behind the warning if that helps.")
    if op == "unsupported":
        return ("I can only answer questions about this car's own data, for example range, efficiency, charging, "
                "ADAS events, warnings and fault codes.")
    if not res.get("ok"):
        return f"I don't have data to answer that: {res.get('reason', 'no matching records')}."
    if op == "range_trend":
        s = (f"Estimated range is {'down' if f['range_change_pct'] < 0 else 'up'} {abs(f['range_change_pct'])}% "
             f"({f['range_prev_km']} → {f['range_now_km']} km) over the last {f['window_days']} days. "
             f"Main reason: {f['cause1']} (+{f['cause1_whkm']} Wh/km); outside temperature fell from "
             f"{f['ambient_prev_c']} to {f['ambient_now_c']} °C.")
        if mode == "engineer":
            s += (f" Consumption {f['whkm_prev']} → {f['whkm_now']} Wh/km. Attribution: {f['cause1']} "
                  f"{f['cause1_whkm']} Wh/km ({f['cause1_share_pct']}%), {f['cause2']} {f['cause2_whkm']} Wh/km "
                  f"({f['cause2_share_pct']}%), {f['cause3']} {f['cause3_whkm']} Wh/km ({f['cause3_share_pct']}%). "
                  f"Heater average {f['heater_kw_prev']} → {f['heater_kw_now']} kW. City trips "
                  f"{f['city_trips_prev']}/{f['trips_prev']} → {f['city_trips_now']}/{f['trips_now']}.")
        return s
    if op == "efficiency_drop":
        s = (f"The largest drop was on {f['drop_date']}: consumption rose from {f['whkm_before']} to "
             f"{f['whkm_after']} Wh/km versus {f['prev_date']}.")
        if mode == "engineer":
            s += (f" Ambient {f['ambient_before_c']} → {f['ambient_after_c']} °C, heater share "
                  f"{f['heater_whkm_before']} → {f['heater_whkm_after']} Wh/km, highway share "
                  f"{f['hwy_share_before_pct']} → {f['hwy_share_after_pct']}%.")
        return s
    if op == "events":
        name = EVN.get(f["event_type"], f["event_type"])
        if f["count"] == 0:
            return f"No {name}s {per}."
        s = f"{f['count']} {name}{'s' if f['count'] != 1 else ''} {per}"
        groups = [f"{f[f'group{i}']} ×{f[f'group{i}_n']}" for i in range(1, 5) if f"group{i}" in f]
        if groups and f["event_type"] in ("adas_disengage", "dtc", "all warnings", "log_warning"):
            s += ": " + ", ".join(groups)
        return s + "."
    if op == "before_event":
        root = NICE.get(f.get("root_cause"), f.get("root_cause") or "no single signal")
        heat_from = (f"{f['cell_session_start_c']} °C at {f['session_start']} to {f['cell_peak_c']} °C in "
                     f"{f['minutes_to_warning']} min") if "cell_session_start_c" in f else \
            f"{f['cell_start_c']} to {f['cell_peak_c']} °C"
        s = (f"Before the warning on {f['event_time']} (during {f['context']}), the coolant pump current was "
             f"{f['pump_a_window']} A instead of its usual {f['pump_a_baseline']} A, so the battery heated from "
             f"{heat_from}. Likely cause: low {root}")
        s += (f", already flagged by fault code {f['prior_dtc']} on {f['prior_dtc_time']}." if "prior_dtc" in f else ".")
        if mode == "engineer":
            s += (f" Causal chain: {f.get('chain')}. Coolant {f['coolant_c_window']} °C vs baseline "
                  f"{f['coolant_c_baseline']} °C, charge power {f['charge_kw_window']} kW vs "
                  f"{f['charge_kw_baseline']} kW, ambient {f['ambient_c_window']} °C.")
            pri = [f[k] for k in ("prior1", "prior2", "prior3") if k in f]
            if pri:
                s += " Earlier: " + " | ".join(pri)
        return s
    if op == "compare_road":
        more = "more" if f["city_vs_highway_pct"] > 0 else "less"
        s = (f"City driving used {f['city_whkm']} Wh/km and highway {f['highway_whkm']} Wh/km: city uses "
             f"{abs(f['city_vs_highway_pct'])}% {more} energy per km.")
        if mode == "engineer":
            s += (f" City {f['city_trips']} trips / {f['city_km']} km / {f['city_kwh']} kWh at {f['city_speed']} km/h avg;"
                  f" highway {f['highway_trips']} trips / {f['highway_km']} km / {f['highway_kwh']} kWh at "
                  f"{f['highway_speed']} km/h avg.")
        return s
    if op == "stat":
        k = f["signal"]
        val = f"{f['value']}{U.get(f['unit'], ' ' + f['unit'])}"
        s = f"The {AGG[f['agg']]} {NICE.get(k, k)} {per} was {val}"
        if "at" in f:
            s += f", on {f['at']}"
        return s + "."
    if op == "trend":
        k = f["signal"]
        return (f"Daily {AGG.get(f['agg'], f['agg'])} {NICE.get(k, k)} is {f['direction']}: {f['first_value']}{_u(k)} "
                f"on {f['first_day']} → {f['last_value']}{_u(k)} on {f['last_day']} ({f['slope_per_day']:+}{_u(k)}/day).")
    if op == "anomalies":
        if f["anomaly_count"] == 0:
            return f"Nothing unusual {per} compared with the 3 weeks before."
        items = [f[k] for k in ("a1", "a2", "a3", "a4") if k in f]
        return f"{f['metrics_flagged']} signals look unusual {per} versus the 3 weeks before: " + "; ".join(items) + "."
    if op == "trips":
        return (f"{f['trips']} trips {per}: {f['km']} km in {f['minutes']} min, {f['kwh']} kWh "
                f"({f['whkm']} Wh/km).")
    if op == "charging":
        return (f"{f['sessions']} charging sessions {per} ({f['dc_sessions']} DC fast), {f['kwh']} kWh in total. "
                f"Hottest: {f['hottest_session']} at {f['hottest_cell_c']} °C with peak {f['hottest_peak_kw']} kW.")
    if op == "latest":
        k = f["signal"]
        return f"Latest {NICE.get(k, k)}: {f['value']}{_u(k)} ({f['at']})."
    if op == "search":
        return f"{f['count']} matching event{'s' if f['count'] != 1 else ''} found."
    return json.dumps(f)


NUM = re.compile(r"-?\d+(?:\.\d+)?")


def allowed_numbers(facts, question, period):
    nums = set()
    for v in list(facts.values()) + [question, period or ""]:
        for n in NUM.findall(str(v)):
            nums.add(float(n))
            nums.add(abs(float(n)))
    return nums


def guard(text, facts, question, period, base_text=None):
    """Two-way check: no number that isn't in the facts, and no number of the exact answer dropped."""
    ok = allowed_numbers(facts, question, period)
    bad = [n for n in NUM.findall(text) if float(n) not in ok and abs(float(n)) not in ok]
    missing = []
    if base_text:
        have = {abs(float(n)) for n in NUM.findall(text)}
        missing = [n for n in NUM.findall(base_text) if abs(float(n)) not in have]
    return not bad and not missing, bad + [f"missing {m}" for m in missing]


def slm_phrase(res, base_text, question):
    facts = res.get("facts", {})
    prompt = (f"<|im_start|>system\nRewrite the answer for a driver in one or two short friendly sentences. "
              f"Keep every number exactly as given. Do not add numbers, causes or advice.<|im_end|>\n"
              f"<|im_start|>user\nQuestion: {question}\nAnswer: {base_text}<|im_end|>\n<|im_start|>assistant\n")
    t = time.perf_counter()
    out = planner.complete(prompt, n_predict=70, slot=planner.SLOT_NARRATOR)
    text = out["content"].strip()
    ok, bad = guard(text, facts, question + " " + base_text, res.get("period_label"), base_text=base_text)
    return {"text": text if ok else base_text, "accepted": ok, "rejected_numbers": bad,
            "ms": round((time.perf_counter() - t) * 1000)}
