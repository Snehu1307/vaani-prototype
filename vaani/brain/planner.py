"""Tier-1 planner: on-device SLM (llama.cpp server) writes a typed JSON plan, never numbers.

Output is constrained by a JSON schema (llama.cpp turns it into a GBNF grammar), so
the model can only emit valid ops / signal keys. The long system prompt is KV-cached
(cache_prompt), so each query only pays for its own ~30 tokens of prefill.
"""
import json
import os
import time
import urllib.request

from ..signals import EVENT_TYPES, SIGNALS, SYNONYMS

LLM_URL = os.environ.get("VAANI_LLM_URL", "http://127.0.0.1:8080")

OPS_DOC = {
    "range_trend": "why driving range dropped, km per charge fell or consumption got worse over a period (compares with the period before)",
    "efficiency_drop": "which single day efficiency dropped the most / energy use per km jumped the most",
    "events": "list discrete events of one event_type (ADAS disengagements, DTCs, harsh braking, warnings)",
    "before_event": "explain what happened before / caused an event such as the overheating warning",
    "compare_road": "compare city vs highway energy consumption",
    "stat": "one number: highest/lowest/average/total of a signal on a past day or period (most 'how hot / how fast / how low' questions)",
    "trend": "how a signal changed day by day (rising/falling)",
    "anomalies": "find unusual days / outliers across signals",
    "trips": "summarise drives / trips (count, km, energy)",
    "charging": "charging sessions history",
    "latest": "the value right now only (current battery level, current odometer); never for a past day",
    "search": "only when the user explicitly asks to search or find text in logs",
    "safety": "the user asks for safety advice or permission (is it safe, should I stop, can I ignore a warning)",
    "unsupported": "anything not answerable from this car's data",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "op": {"type": "string", "enum": list(OPS_DOC)},
        "signal": {"type": "string", "enum": list(SIGNALS) + ["none"]},
        "event_type": {"type": "string", "enum": list(EVENT_TYPES) + ["none"]},
    },
    "required": ["op", "signal", "event_type"],
}

EXAMPLES = [
    ("how warm were the cells while charging last week", {"op": "stat", "signal": "cell_temp_max_c", "event_type": "none"}),
    ("is my coolant pump weakening?", {"op": "trend", "signal": "pump_current_a", "event_type": "none"}),
    ("what did the car do just before it reported the thermal fault", {"op": "before_event", "signal": "none", "event_type": "overtemp_warning"}),
    ("did lane assist give up on me on the motorway", {"op": "events", "signal": "none", "event_type": "adas_disengage"}),
    ("how many kWh went into the cabin heater on Monday", {"op": "stat", "signal": "heater_kw", "event_type": "none"}),
    ("anything odd with the car lately?", {"op": "anomalies", "signal": "none", "event_type": "none"}),
    ("am I using more energy in town than out of town", {"op": "compare_road", "signal": "none", "event_type": "none"}),
    ("what was the lowest pack voltage on tuesday", {"op": "stat", "signal": "pack_v", "event_type": "none"}),
    ("were there any diagnostic codes this month", {"op": "events", "signal": "none", "event_type": "dtc"}),
    ("is it fine to keep going with the warning light on", {"op": "safety", "signal": "none", "event_type": "none"}),
    ("book me a table for dinner", {"op": "unsupported", "signal": "none", "event_type": "none"}),
    ("do I need to stop driving immediately", {"op": "safety", "signal": "none", "event_type": "none"}),
]


def system_prompt():
    lines = ["You turn questions about an electric car's own logged data into a JSON query plan.",
             "You never answer the question and never write numbers. Time periods and min/max/average are handled elsewhere.",
             "", "ops:"]
    lines += [f"- {k}: {v}" for k, v in OPS_DOC.items()]
    lines += ["", "signals:"]
    lines += [f"- {k}: {', '.join(SYNONYMS.get(k, [k]))}" for k in SIGNALS]
    lines += ["", "event_type: " + ", ".join(EVENT_TYPES), "", "Examples:"]
    for q, p in EXAMPLES:
        lines.append(f"Q: {q}\nA: {json.dumps(p)}")
    return "\n".join(lines)


SYSTEM = system_prompt()


def _chat(system, user):
    return f"<|im_start|>system\n{system}<|im_end|>\n<|im_start|>user\n{user}<|im_end|>\n<|im_start|>assistant\n"


SLOT_PLANNER, SLOT_NARRATOR = 0, 1     # separate KV slots so neither evicts the other's cached prefix


def complete(prompt, n_predict=96, schema=None, timeout=120, slot=SLOT_PLANNER):
    body = {"prompt": prompt, "n_predict": n_predict, "temperature": 0.0, "cache_prompt": True, "stream": False,
            "id_slot": slot}
    if schema:
        body["json_schema"] = schema
    req = urllib.request.Request(LLM_URL + "/completion", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def available():
    try:
        with urllib.request.urlopen(LLM_URL + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def plan(question):
    t = time.perf_counter()
    out = complete(_chat(SYSTEM, question), n_predict=48, schema=SCHEMA)
    p = json.loads(out["content"])
    p = {k: (None if v == "none" else v) for k, v in p.items()}
    timings = out.get("timings", {})
    return p, {"ms": round((time.perf_counter() - t) * 1000), "prompt_tokens_new": timings.get("prompt_n"),
               "gen_tokens": timings.get("predicted_n"), "gen_tps": round(timings.get("predicted_per_second", 0), 1)}


def warm():
    """Prefill the cached system prompt once at boot."""
    try:
        complete(_chat(SYSTEM, "warm up"), n_predict=1)
    except Exception:
        pass
