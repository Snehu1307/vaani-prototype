"""One-shot CLI: python -m vaani.cli [--engineer] [--slm-phrase] "question" ["question" ...]"""
import argparse
import json

from .brain.pipeline import Vaani


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("questions", nargs="+")
    ap.add_argument("--engineer", action="store_true")
    ap.add_argument("--slm-phrase", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    v = Vaani()
    out = []
    for q in a.questions:
        r = v.ask(q, mode="engineer" if a.engineer else "driver", narrate="slm" if a.slm_phrase else "template")
        if a.json:
            out.append(r)
            continue
        tier = ("Tier 1 (SLM plan)" if r["tier"] == 1 else
                f"Tier 0 (router conf {r['route']['confidence']})" if r["tier"] == 0 else
                f"Tier 0 fallback, SLM off (router conf {r['route']['confidence']})")
        print(f"Q: {q}")
        print(f"A: {r['answer']}")
        extra = f", SLM {r['llm']['gen_tokens']} tok @ {r['llm']['gen_tps']} tok/s" if r.get("llm") else ""
        print(f"   [{tier}, plan op={r['plan']['op']}, {r['timing_ms']['total']:.0f} ms{extra}]")
        print()
    if a.json:
        print(json.dumps(out, default=str, indent=1))


if __name__ == "__main__":
    main()
