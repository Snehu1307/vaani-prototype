"""VAANI local HTTP server: IVI / service-console UI + JSON API. Binds to the vehicle-internal interface only.

    python -m vaani.api.server [--port 8000]
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..brain import planner
from ..brain.pipeline import Vaani, rss_mb
from ..ingest.live import LiveIngest
from ..store import Store

STATIC = os.path.join(os.path.dirname(__file__), "static")
APP = {}


def cgroup_mem():
    out = {}
    for k, f in (("current_mb", "/sys/fs/cgroup/memory.current"), ("peak_mb", "/sys/fs/cgroup/memory.peak"),
                 ("limit_mb", "/sys/fs/cgroup/memory.max")):
        try:
            v = open(f).read().strip()
            out[k] = None if v == "max" else round(int(v) / 1048576)
        except OSError:
            pass
    try:
        for line in open("/sys/fs/cgroup/memory.stat"):
            k, v = line.split()
            if k in ("anon", "file"):
                out[k + "_mb"] = round(int(v) / 1048576)
    except OSError:
        pass
    return out


def llama_mem():
    """llama-server RSS split: anon (KV cache, compute buffers) vs file (mmapped GGUF weights, reclaimable)."""
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    if open(f"/proc/{pid}/cmdline").read().split("\0")[0].endswith("llama-server"):
                        st = {l.split(":")[0]: l.split()[1] for l in open(f"/proc/{pid}/status") if l.startswith(("VmRSS", "RssAnon", "RssFile", "VmHWM"))}
                        return {k: round(int(v) / 1024) for k, v in st.items()}
                except OSError:
                    continue
    except OSError:
        pass
    return None


def llama_rss():
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    if open(f"/proc/{pid}/cmdline").read().split("\0")[0].endswith("llama-server"):
                        for line in open(f"/proc/{pid}/status"):
                            if line.startswith("VmRSS"):
                                return round(int(line.split()[1]) / 1024)
                except OSError:
                    continue
    except OSError:
        pass
    return None


def status():
    s = APP["store"]
    span = s.q("SELECT min(ts) AS a, max(ts) AS b, count(*) AS n FROM signals_1hz")[0]
    trips = s.q("SELECT count(*) AS n FROM trips")[0]["n"]
    evs = s.eq("SELECT count(*) AS n FROM events")[0]["n"]
    size = sum(os.path.getsize(os.path.join(s.data_dir, f)) for f in os.listdir(s.data_dir)
               if f.endswith((".duckdb", ".db", ".wal", "-wal")))
    live = APP.get("live")
    return {"rows": span["n"], "from": str(span["a"])[:16], "to": str(span["b"])[:16], "trips": trips, "events": evs,
            "store_mb": round(size / 1e6, 1), "python_rss_mb": rss_mb(), "llama_rss_mb": llama_rss(),
            "cgroup": cgroup_mem(), "cpus": os.cpu_count(), "affinity": len(os.sched_getaffinity(0))
            if hasattr(os, "sched_getaffinity") else None,
            "slm": os.path.basename(os.environ.get("VAANI_SLM", "qwen2.5-1.5b-instruct-q4_k_m.gguf")),
            "slm_up": APP["vaani"].use_llm, "live": dict(live["ing"].stats) if live else None,
            "live_running": bool(live and live["proc"].poll() is None)}


def start_live(speed=20.0):
    if APP.get("live") and APP["live"]["proc"].poll() is None:
        return {"started": False, "reason": "already running"}
    if APP.get("live"):
        APP["live"]["ing"].shutdown()
    ing = LiveIngest(APP["store"]).start()
    soc = APP["store"].q("SELECT soc_pct FROM signals_1hz WHERE soc_pct IS NOT NULL ORDER BY ts DESC LIMIT 1")
    cmd = [sys.executable, "-m", "vaani.sim.emit", "--day", "42", "--speed", str(speed), "--sessions", "1"]
    if soc:
        cmd += ["--soc", f"{soc[0]['soc_pct']:.1f}"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    APP["live"] = {"ing": ing, "proc": proc, "t0": time.time()}

    def reaper():
        proc.wait()
        time.sleep(1.5)
        ing.norm.flush()
    threading.Thread(target=reaper, daemon=True).start()
    return {"started": True}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, open(os.path.join(STATIC, "index.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(200, status())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/ask":
            q = (req.get("q") or "").strip()[:300]
            if not q:
                return self._send(400, {"error": "empty question"})
            with APP["ask_lock"]:          # one query at a time on 2 cores
                r = APP["vaani"].ask(q, mode=req.get("mode", "driver"), narrate=req.get("narrate", "template"))
            r["cgroup"] = cgroup_mem()
            r["llama_rss_mb"] = llama_rss()
            return self._send(200, r)
        if self.path == "/api/live":
            return self._send(200, start_live(float(req.get("speed", 20))))
        self._send(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default=os.environ.get("VAANI_BIND", "0.0.0.0"))
    a = ap.parse_args()
    store = Store()
    APP.update(store=store, vaani=Vaani(store=store), ask_lock=threading.Lock())
    print(f"[vaani] UI on http://{a.host}:{a.port}  SLM {'up' if APP['vaani'].use_llm else 'OFF (Tier 0 only)'}",
          flush=True)
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()


if __name__ == "__main__":
    main()
