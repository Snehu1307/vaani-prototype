"""Runs the evaluation set through VAANI and writes results/eval_<label>.{json,txt}.

    python -m eval.run_eval --label pi-class-2core [--phrase 20]
Metrics: plan accuracy (op + slots), answer accuracy (key fact vs simulator truth),
latency p50/p95 per tier, memory (cgroup peak, SLM RSS, VAANI RSS), guard pass rate.
"""
import argparse
import json
import os
import platform
import statistics
import time

from vaani.api.server import cgroup_mem, llama_mem, llama_rss
from vaani.brain.pipeline import Vaani, rss_mb
from vaani.store import DATA_DIR

from .questions import build

RESULTS = os.environ.get("VAANI_RESULTS", os.path.join(os.path.dirname(__file__), "..", "results"))


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100
    f = int(k)
    return round(xs[f] + (xs[min(f + 1, len(xs) - 1)] - xs[f]) * (k - f), 1)


def close(a, g, tol=0.0, tol_pct=0.0):
    if a is None or g is None:
        return False
    return abs(float(a) - float(g)) <= max(tol, abs(float(g)) * tol_pct / 100)


def score(item, r):
    plan, facts = r["plan"], r.get("facts", {})
    plan_ok = plan["op"] == item["gold_op"] and all(plan.get(k) == v for k, v in item["gold_slots"].items())
    c = item["check"]
    if c is None:
        ans_ok = plan_ok
    else:
        v = facts.get(c["fact"])
        if "equals" in c:
            ans_ok = v == c["equals"]
        else:
            ans_ok = close(v, c["value"], c.get("tol", 0), c.get("tol_pct", 0))
        for k, want in c.get("and", {}).items():
            ans_ok = ans_ok and facts.get(k) == want
        for k, (want, tp) in c.get("and_value", {}).items():
            ans_ok = ans_ok and close(facts.get(k), want, 0, tp)
    return plan_ok, ans_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--phrase", type=int, default=20, help="questions to also run with SLM phrasing + guard")
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    os.makedirs(RESULTS, exist_ok=True)
    qs = build(os.path.join(DATA_DIR, "truth.json"))
    t_boot = time.perf_counter()
    v = Vaani(use_llm=not a.no_llm)
    boot_s = time.perf_counter() - t_boot
    rows = []
    print(f"[eval] {len(qs)} questions, SLM {'on' if v.use_llm else 'off'}, boot {boot_s:.1f} s", flush=True)
    for it in qs:
        r = v.ask(it["q"])
        p_ok, a_ok = score(it, r)
        rows.append({"id": it["id"], "group": it["group"], "q": it["q"], "tier": r["tier"],
                     "conf": r["route"]["confidence"], "op": r["plan"]["op"], "gold_op": it["gold_op"],
                     "plan_ok": p_ok, "answer_ok": a_ok, "ms": r["timing_ms"]["total"],
                     "llm_ms": r["llm"]["ms"] if r.get("llm") else None,
                     "gen_tps": r["llm"]["gen_tps"] if r.get("llm") else None, "answer": r["answer"]})
        mark = "ok " if a_ok else "XX "
        print(f"{mark}{it['id']:3d} T{r['tier']!s:<10} {r['timing_ms']['total']:8.1f} ms  {it['q'][:70]}", flush=True)
    phr = []
    if v.use_llm and a.phrase:
        for it in [q for q in qs if q["group"] in ("case", "stat")][:a.phrase]:
            r = v.ask(it["q"], narrate="slm")
            if r.get("phrase"):
                phr.append({"q": it["q"], "accepted": r["phrase"]["accepted"], "ms": r["phrase"]["ms"],
                            "text": r["phrase"]["text"], "rejected_numbers": r["phrase"]["rejected_numbers"]})
    mem = cgroup_mem()
    summary = {"label": a.label, "machine": platform.machine(), "cpus_visible": len(os.sched_getaffinity(0))
               if hasattr(os, "sched_getaffinity") else os.cpu_count(), "slm": os.path.basename(
                   os.environ.get("VAANI_SLM", "qwen2.5-1.5b-instruct-q4_k_m.gguf")) if v.use_llm else None,
               "n": len(rows), "boot_s": round(boot_s, 1),
               "plan_accuracy": round(100 * sum(r["plan_ok"] for r in rows) / len(rows), 1),
               "answer_accuracy": round(100 * sum(r["answer_ok"] for r in rows) / len(rows), 1),
               "memory": {"cgroup": mem, "llama_rss_mb": llama_rss(), "llama": llama_mem(), "vaani_rss_mb": rss_mb()}}
    groups = {}
    for r in rows:
        g = groups.setdefault(r["group"], {"n": 0, "plan": 0, "ans": 0})
        g["n"] += 1; g["plan"] += r["plan_ok"]; g["ans"] += r["answer_ok"]
    summary["by_group"] = {k: {"n": g["n"], "plan_acc": round(100 * g["plan"] / g["n"], 1),
                               "answer_acc": round(100 * g["ans"] / g["n"], 1)} for k, g in groups.items()}
    tiers = {}
    for r in rows:
        tiers.setdefault(str(r["tier"]), []).append(r["ms"])
    summary["latency_ms"] = {k: {"n": len(x), "p50": pct(x, 50), "p95": pct(x, 95), "max": round(max(x), 1)}
                             for k, x in tiers.items()}
    allms = [r["ms"] for r in rows]
    summary["latency_ms"]["all"] = {"n": len(allms), "p50": pct(allms, 50), "p95": pct(allms, 95)}
    summary["under_2s_pct"] = round(100 * sum(x < 2000 for x in allms) / len(allms), 1)
    tps = [r["gen_tps"] for r in rows if r["gen_tps"]]
    if tps:
        summary["slm_gen_tokens_per_s_median"] = statistics.median(tps)
    if phr:
        summary["phrasing"] = {"n": len(phr), "guard_accepted_pct": round(100 * sum(p["accepted"] for p in phr) / len(phr), 1),
                               "p50_ms": pct([p["ms"] for p in phr], 50)}
    out = {"summary": summary, "rows": rows, "phrasing": phr}
    with open(os.path.join(RESULTS, f"eval_{a.label}.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)
    lines = [f"VAANI evaluation: {a.label}", "=" * 60, json.dumps(summary, indent=1, default=str)]
    wrong = [r for r in rows if not r["answer_ok"]]
    if wrong:
        lines += ["", "Incorrect answers:"] + [f"  #{r['id']} [{r['group']}] {r['q']}\n      op={r['op']} gold={r['gold_op']}"
                                               f" -> {r['answer']}" for r in wrong]
    txt = "\n".join(lines)
    open(os.path.join(RESULTS, f"eval_{a.label}.txt"), "w").write(txt)
    print(txt)


if __name__ == "__main__":
    main()
