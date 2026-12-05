"""Hybrid query brain: router -> (Tier 0 template | Tier 1 SLM plan) -> engine -> narrator."""
import datetime as dt
import os
import resource
import time

from ..store import Store
from . import narrator, planner, slots
from .engine import Engine
from .router import Router

TIER0_CONF = float(os.environ.get("VAANI_TIER0_CONF", "0.80"))
TIER0_MARGIN = float(os.environ.get("VAANI_TIER0_MARGIN", "0.08"))
DEFAULT_DAYS = {"range_trend": 14, "events": 7, "stat": 7, "trend": 14, "anomalies": 7, "charging": 14,
                "trips": None, "efficiency_drop": 0, "before_event": 0, "compare_road": 0, "search": 0, "latest": 0,
                "safety": 0, "unsupported": 0}
NEEDS = {"stat": "signal", "trend": "signal", "events": "event_type", "latest": "signal"}


def rss_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if r > 1e7 else r / 1024, 1)   # macOS bytes, Linux KiB


class Vaani:
    def __init__(self, data_dir=None, use_llm=True, store=None):
        if store is None:
            store = Store(data_dir, read_only=True) if data_dir else Store(read_only=True)
        self.store = store
        self.engine = Engine(self.store)
        self.router = Router()
        self.use_llm = use_llm and planner.available()
        if self.use_llm:
            planner.warm()

    def _period(self, op, sl):
        if sl["period"]:
            return sl["period"]
        ref = slots.now()
        days = DEFAULT_DAYS.get(op, 7)
        if op == "trips":
            d = dt.datetime(ref.year, ref.month, ref.day) - dt.timedelta(days=1)
            return d, d + dt.timedelta(days=1), "yesterday (" + d.strftime("%a %d %b") + ")"
        if not days:
            return dt.datetime(2000, 1, 1), ref, "all history"
        return ref - dt.timedelta(days=days), ref, f"last {days} days"

    def ask(self, question, mode="driver", narrate="template", force_tier=None):
        t0 = time.perf_counter()
        sl = slots.extract(question)
        route = self.router.route(question)
        t_route = time.perf_counter()
        intent = route["intent"]
        need = NEEDS.get(intent)
        tier0 = route["confidence"] >= TIER0_CONF and route["margin"] >= TIER0_MARGIN and (not need or sl.get(need))
        if force_tier is not None:
            tier0 = force_tier == 0
        llm = None
        if not tier0 and not self.use_llm and route["confidence"] < 0.6:
            plan = {"op": "clarify", "signal": None, "agg": None, "event_type": None, "road_type": None}
            tier = "0-fallback"
        elif tier0 or not self.use_llm:
            plan = {"op": intent, "signal": sl["signal"], "agg": sl["agg"], "event_type": sl["event_type"],
                    "road_type": sl["road_type"]}
            if intent == "search":
                plan["text"] = question
            tier = 0 if tier0 else "0-fallback"
        else:
            plan, llm = planner.plan(question)
            plan.setdefault("agg", None)
            plan.setdefault("road_type", None)
            for k in ("signal", "agg", "event_type", "road_type"):     # deterministic slots win when present
                if sl.get(k):
                    plan[k] = sl[k]
            # consistency rules: a past period or an aggregation contradicts "latest"
            if plan["op"] == "latest" and (sl["period"] or sl["agg"]):
                plan["op"] = "stat"
            if plan["op"] == "search":
                plan["text"] = question
            tier = 1
        t_plan = time.perf_counter()
        start, end, label = self._period(plan["op"], sl)
        plan.update({"start": start, "end": end, "period_label": label})
        if plan["op"] == "clarify":
            res = {"op": "clarify", "ok": False, "facts": {}, "sql": [], "reason": "clarify"}
            answer = ("I'm not sure what you're asking. I can answer questions about this car's range, efficiency, "
                      "charging, battery temperature, ADAS events, warnings and fault codes.")
        elif plan["op"] in NEEDS and not plan.get(NEEDS[plan["op"]]):
            res = {"op": plan["op"], "ok": False, "facts": {}, "sql": [],
                   "reason": "clarify"}
            answer = ("Which signal do you mean? For example battery temperature, speed, state of charge, "
                      "charging power or coolant pump current.") if NEEDS[plan["op"]] != "event_type" else \
                ("Which events? For example ADAS disengagements, fault codes, harsh braking or warnings.")
        else:
            res = self.engine.run(plan)
            answer = narrator.template(res, plan, mode)
        t_exec = time.perf_counter()
        phr = None
        if narrate == "slm" and self.use_llm and res.get("ok"):
            phr = narrator.slm_phrase(res, answer, question)
            answer = phr["text"]
        t_end = time.perf_counter()
        ms = lambda a, b: round((b - a) * 1000, 1)
        return {
            "question": question, "answer": answer, "tier": tier, "route": route, "plan": {
                k: (v.isoformat(sep=" ") if isinstance(v, dt.datetime) else v) for k, v in plan.items()},
            "ok": res.get("ok", False), "facts": res.get("facts", {}), "table": res.get("table"),
            "chart": res.get("chart"), "cites": res.get("cites"), "z": res.get("z"), "sql": res.get("sql"),
            "llm": llm, "phrase": phr,
            "timing_ms": {"route": ms(t0, t_route), "plan": ms(t_route, t_plan), "execute": ms(t_plan, t_exec),
                          "narrate": ms(t_exec, t_end), "total": ms(t0, t_end)},
            "rss_mb": rss_mb(),
        }
