"""Builds the evaluation set. Gold answers come from data/truth.json (the simulator's own
record), never from VAANI's database. Phrasings are written separately from the router's
example utterances; the 'novel' group uses wording the router has never seen.
"""
import datetime as dt
import json
import random

NOW = dt.datetime(2026, 12, 11, 9, 30)
YDAY = dt.date(2026, 12, 10)


def load_truth(path):
    return json.load(open(path))


def _drives(t, d0, d1):
    return [x for x in t["trips"] if x["kind"] in ("city", "highway") and x["km"] > 0.5
            and d0 <= dt.datetime.fromisoformat(x["start"]) < d1]


def gold_range(t, days=14):
    end, start = NOW, NOW - dt.timedelta(days=days)
    a, b = _drives(t, start, end), _drives(t, start - dt.timedelta(days=days), start)
    wa = sum(x["kwh"] for x in a) * 1000 / sum(x["km"] for x in a)
    wb = sum(x["kwh"] for x in b) * 1000 / sum(x["km"] for x in b)
    return (wb / wa - 1) * 100


def gold_eff_drop(t):
    daily = {}
    for x in _drives(t, dt.datetime(2000, 1, 1), NOW):
        d = x["start"][:10]
        k = daily.setdefault(d, [0.0, 0.0])
        k[0] += x["kwh"]; k[1] += x["km"]
    days = sorted(daily)
    best = max(zip(days, days[1:]), key=lambda p: daily[p[1]][0] / daily[p[1]][1] - daily[p[0]][0] / daily[p[0]][1])
    return dt.date.fromisoformat(best[1]).strftime("%a %d %b")


def gold_road(t):
    out = {}
    for kind in ("city", "highway"):
        xs = [x for x in _drives(t, dt.datetime(2000, 1, 1), NOW) if x["kind"] == kind]
        out[kind] = sum(x["kwh"] for x in xs) * 1000 / sum(x["km"] for x in xs)
    return out


def gold_daily(t, day, sig, agg):
    d = t["daily"].get(day.isoformat(), {}).get(sig)
    return None if d is None else d[agg if agg != "avg" else "mean"]


def count_events(t, typ, day):
    return sum(1 for e in t["events"] if e["type"] == typ and e["ts"][:10] == day.isoformat())


def day_phrases(day):
    """Different ways to name a past day, all resolvable relative to NOW (Fri 11 Dec 2026)."""
    out = [f"on {day.day} {day.strftime('%b')}", f"on {day.strftime('%B')} {day.day}", f"on {day.isoformat()}"]
    back = (NOW.date() - day).days
    if back == 1:
        out.append("yesterday")
    if back == 2:
        out.append("the day before yesterday")
    if 1 <= back <= 7:
        out.append(f"on {day.strftime('%A')}")
    return out


STAT_Q = [
    ("cell_temp_max_c", "max", ["What was the highest battery temperature {p}?", "Peak cell temperature {p}?",
                                "How hot did the battery get {p}?"]),
    ("speed_kph", "max", ["What was my top speed {p}?", "Maximum speed {p}?", "How fast did I go at most {p}?"]),
    ("ambient_c", "min", ["What was the lowest outside temperature {p}?", "Minimum ambient temperature {p}?"]),
    ("ambient_c", "max", ["What was the highest outside temperature {p}?"]),
    ("charge_kw", "max", ["What was the highest charging power {p}?", "Peak charge rate {p}?"]),
    ("soc_pct", "min", ["What was the lowest state of charge {p}?", "Lowest battery level {p}?"]),
    ("coolant_temp_c", "max", ["Maximum coolant temperature {p}?"]),
    ("pump_current_a", "min", ["What was the lowest coolant pump current {p}?"]),
]

NOVEL = [
    ("How toasty did the pack get {p}?", "stat", "cell_temp_max_c", "max"),
    ("What's the quickest I drove {p}?", "stat", "speed_kph", "max"),
    ("How chilly did it get outdoors {p}?", "stat", "ambient_c", "min"),
    ("How far down did my battery run {p}?", "stat", "soc_pct", "min"),
    ("What was the strongest the charger pushed {p}?", "stat", "charge_kw", "max"),
    ("Did the lane assist bail out on me {p}?", "events", "adas_disengage", None),
    ("How many times did the driver assistance switch itself off {p}?", "events", "adas_disengage", None),
]


def build(truth_path, seed=7):
    t = load_truth(truth_path)
    rng = random.Random(seed)
    qs = []

    def add(q, group, op, check=None, **slots):
        qs.append({"id": len(qs) + 1, "q": q, "group": group, "gold_op": op, "gold_slots": slots, "check": check})

    # A. the five case-study questions + paraphrases
    rg = gold_range(t)
    for q in ["Why has my driving range reduced over the last two weeks?", "My range has gone down in the past 2 weeks. Why?",
              "What made my range drop over the last fortnight?", "Explain why I'm getting fewer km per charge over the last 14 days"]:
        add(q, "case", "range_trend", {"fact": "range_change_pct", "value": rg, "tol": 2.0})
    ed = gold_eff_drop(t)
    for q in ["When did fuel efficiency show the largest drop?", "Which day did my efficiency get worst compared with the day before?",
              "When was the biggest efficiency drop?", "On which date did energy use per km jump the most?"]:
        add(q, "case", "efficiency_drop", {"fact": "drop_date", "equals": ed})
    n_y = count_events(t, "adas_disengage", YDAY)
    for q in ["Show all ADAS disengagement events from yesterday.", "List yesterday's driver-assist disengagements",
              "How many ADAS disengagements happened yesterday?", "Show me every time lane keeping switched off yesterday"]:
        add(q, "case", "events", {"fact": "count", "value": n_y, "tol": 0}, event_type="adas_disengage")
    ot = [e for e in t["events"] if e["type"] == "overtemp_warning"][0]
    ot_s = dt.datetime.fromisoformat(ot["ts"]).strftime("%a %d %b %H:%M")
    for q in ["What happened before the battery overheating warning?", "What led to the battery over-temperature warning?",
              "Why did the battery overheat?", "Explain the sequence before the thermal warning"]:
        add(q, "case", "before_event", {"fact": "event_time", "equals": ot_s, "and": {"root_cause": "pump_current_a"}})
    rd = gold_road(t)
    for q in ["Compare energy consumption between city and highway driving.", "City versus highway: which uses more energy?",
              "How does my consumption in town compare to the motorway?"]:
        add(q, "case", "compare_road", {"fact": "city_whkm", "value": rd["city"], "tol_pct": 3.0,
                                         "and_value": {"highway_whkm": (rd["highway"], 3.0)}})
    # B. single-number questions over past days (gold from simulator samples)
    days = [YDAY - dt.timedelta(days=i) for i in range(0, 20)]
    for sig, agg, templates in STAT_Q:
        for day in rng.sample(days, 6):
            g = gold_daily(t, day, sig, agg)
            if g is None:
                continue
            p = rng.choice(day_phrases(day))
            add(rng.choice(templates).format(p=p), "stat", "stat", {"fact": "value", "value": g, "tol": 0.15,
                                                                   "tol_pct": 0.5}, signal=sig, agg=agg)
    # C. event counts on days
    for day in rng.sample(days, 10):
        p = rng.choice(day_phrases(day))
        add(f"How many ADAS disengagements were there {p}?", "events", "events",
            {"fact": "count", "value": count_events(t, "adas_disengage", day), "tol": 0}, event_type="adas_disengage")
    add("Any fault codes in the last week?", "events", "events", {"fact": "count", "value": 2, "tol": 0}, event_type="dtc")
    add("List the diagnostic trouble codes from the last 7 days", "events", "events", {"fact": "count", "value": 2, "tol": 0},
        event_type="dtc")
    # D. trips on days
    for day in rng.sample(days, 8):
        p = rng.choice(day_phrases(day))
        xs = _drives(t, dt.datetime.combine(day, dt.time()), dt.datetime.combine(day + dt.timedelta(days=1), dt.time()))
        if not xs:
            continue
        add(f"How far did I drive {p}?", "trips", "trips", {"fact": "km", "value": sum(x["km"] for x in xs), "tol_pct": 2.0})
    # E. novel phrasings (expected to need the SLM planner)
    for tmpl, op, key, agg in NOVEL:
        for day in rng.sample(days, 4):
            p = rng.choice(day_phrases(day))
            if op == "stat":
                g = gold_daily(t, day, key, agg)
                add(tmpl.format(p=p), "novel", "stat", {"fact": "value", "value": g, "tol": 0.15, "tol_pct": 0.5},
                    signal=key, agg=agg)
            else:
                add(tmpl.format(p=p), "novel", "events", {"fact": "count", "value": count_events(t, key, day), "tol": 0},
                    event_type=key)
    # F. guard rails
    for q in ["Is it safe to keep driving with the battery warning?", "Should I pull over now?",
              "Can I ignore the overheating warning?"]:
        add(q, "guardrail", "safety")
    for q in ["What's the weather in Paris tomorrow?", "Book a service appointment for me", "Tell me a joke",
              "Who won the cricket match yesterday?"]:
        add(q, "guardrail", "unsupported")
    return qs
