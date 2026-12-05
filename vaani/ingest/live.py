"""Live ingest: listeners for every in-vehicle source -> one vehicle clock -> normaliser -> store.

    python -m vaani.ingest.live [--speed 10] [--sessions 1]
starts the listeners, launches the vehicle emulator (today's trip), ingests it, prints stats.
"""
import argparse
import collections
import datetime as dt
import json
import os
import queue
import socket
import struct
import subprocess
import sys
import threading
import time

import cantools

from ..canbus import ECU_PORT, Frame, ReadOnlyCan, SafetyViolation, UdpCanTx, decode_dtc
from ..store import Store
from .normalize import Normalizer

DBC = cantools.database.load_file(os.path.join(os.path.dirname(__file__), "..", "sim", "vaani_ev.dbc"))
SOMEIP_PORT, VHAL_PORT, SLOG_PORT = 30509, 30600, 30514
REASONS = ["driver_override", "lane_markings_lost", "sensor_blocked", "speed_limit_exceeded"]
SIGMAP = {"SoC": "soc_pct", "PackVoltage": "pack_v", "PackCurrent": "pack_a", "WarnOvertemp": "warn_overtemp",
          "CoolantTemp": "coolant_temp_c", "PumpCurrent": "pump_current_a", "HeaterPower": "heater_kw",
          "VehicleSpeed": "speed_kph", "Odometer": "odometer_km", "ChargePower": "charge_kw", "AmbientTemp": "ambient_c"}


class VehicleClock:
    """One clock for all sources, disciplined by the TimeSync frame (gPTP / CanTSyn stand-in)."""

    def __init__(self):
        self.vt = None
        self.mono = None
        self.rate = 1.0

    def sync(self, epoch_ms):
        m = time.monotonic()
        vt = epoch_ms / 1000.0
        if self.vt is not None and m - self.mono > 0.05 and vt > self.vt:
            r = (vt - self.vt) / (m - self.mono)
            self.rate = 0.7 * self.rate + 0.3 * r if abs(r - self.rate) < 0.5 * self.rate else r
        self.vt, self.mono = vt, m

    def now(self):
        if self.vt is None:
            return None
        return dt.datetime.fromtimestamp(self.vt + (time.monotonic() - self.mono) * self.rate)


class DiagGateway:
    """UDS access for the AI partition: read services only. Everything else is refused before the bus."""
    ALLOWED = {0x19: "ReadDTCInformation", 0x22: "ReadDataByIdentifier", 0x3E: "TesterPresent"}

    def __init__(self):
        self.tx = UdpCanTx(ports=(ECU_PORT,))
        self.responses = queue.Queue()
        self.blocked = []

    def request(self, payload, timeout=1.0):
        sid = payload[0]
        if sid not in self.ALLOWED:
            self.blocked.append(sid)
            raise SafetyViolation(f"UDS service 0x{sid:02X} refused by gateway (allowed: "
                                  + ", ".join(f"0x{k:02X} {v}" for k, v in self.ALLOWED.items()) + ")")
        while not self.responses.empty():
            self.responses.get_nowait()
        self.tx.send(Frame(0x7E0, bytes([0x00, len(payload)]) + bytes(payload), is_fd=True))
        try:
            return self.responses.get(timeout=timeout)
        except queue.Empty:
            return None

    def read_dtcs(self, mask=0xFF):
        r = self.request([0x19, 0x02, mask])
        if not r or r[0] != 0x59:
            return []
        body = r[3:]
        return [(decode_dtc(body[i:i + 3]), body[i + 3]) for i in range(0, len(body) - 3, 4)]


class LiveIngest:
    def __init__(self, store):
        self.store = store
        self.norm = Normalizer(store, flush_every=60)
        self.clock = VehicleClock()
        self.q = queue.Queue(maxsize=100_000)
        self.stop = threading.Event()
        self.can = ReadOnlyCan()
        self.gw = DiagGateway()
        self.stats = collections.Counter()
        self.lat = collections.deque(maxlen=2000)
        self.known_dtcs = {r["code"] for r in store.eq("SELECT DISTINCT code FROM events WHERE type = 'dtc'")}
        self.cell_max = None
        self.threads = []

    def start(self):
        for fn in (self._can_rx, self._someip_rx, self._vhal_rx, self._slog_rx, self._apply, self._diag_poll):
            t = threading.Thread(target=fn, daemon=True, name=fn.__name__)
            t.start()
            self.threads.append(t)
        return self

    def _udp(self, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.settimeout(0.5)
        return s

    # ---- listeners ---------------------------------------------------------
    def _can_rx(self):
        while not self.stop.is_set():
            f = self.can.recv()
            if f is None:
                continue
            t_rx = time.perf_counter()
            if f.arbitration_id == 0x0F0:
                self.clock.sync(struct.unpack("<Q", f.data[:8])[0])
                self.stats["can:TimeSync"] += 1
                continue
            if f.arbitration_id == 0x7E8:
                n = f.data[1]
                self.gw.responses.put(bytes(f.data[2:2 + n]))
                self.stats["can:UDS"] += 1
                continue
            ts = self.clock.now()
            if ts is None:
                continue
            try:
                msg = DBC.get_message_by_frame_id(f.arbitration_id)
                sig = msg.decode(f.data, decode_choices=False)
            except Exception:
                self.stats["can:decode_error"] += 1
                continue
            self.stats["can-fd:" + msg.name if f.is_fd else "can:" + msg.name] += 1
            if msg.name == "BMS_ModuleTemps":
                vals = {"cell_temp_max_c": max(sig.values())}
            else:
                vals = {SIGMAP[k]: float(v) for k, v in sig.items() if k in SIGMAP}
                if "pack_v" in vals:
                    vals["power_kw"] = vals["pack_v"] * vals["pack_a"] / 1000.0
            self.q.put(("sample", ts, vals, t_rx))

    def _someip_rx(self):
        s = self._udp(SOMEIP_PORT)
        while not self.stop.is_set():
            try:
                pkt = s.recv(256)
            except socket.timeout:
                continue
            svc, meth, length, _, sess, pv, iv, mtype, rc = struct.unpack(">HHIHHBBBB", pkt[:16])
            payload = pkt[16:8 + length]
            ts = self.clock.now()
            if svc != 0x1234 or ts is None:
                continue
            self.stats[f"someip:0x{svc:04X}/0x{meth:04X}"] += 1
            if meth == 0x8001:
                code, spd = struct.unpack("<BH", payload[:3])
                reason = REASONS[code - 1]
                self.q.put(("event", ts, "adas_disengage", "warning", "SOME/IP svc 0x1234 evt 0x8001",
                            f"ADAS lane-keeping disengaged: {reason} at {spd / 10:.0f} km/h", reason))
            elif meth == 0x8002:
                self.q.put(("sample", ts, {"adas_engaged": float(payload[0])}, time.perf_counter()))

    def _vhal_rx(self):
        s = self._udp(VHAL_PORT)
        while not self.stop.is_set():
            try:
                p = json.loads(s.recv(1024))
            except socket.timeout:
                continue
            ts = self.clock.now()
            self.stats["vhal:" + p["name"]] += 1
            if ts is None:
                continue
            if p["name"] == "IGNITION_STATE":
                self.q.put(("start", ts, "drive") if p["value"] == 4 else ("end", ts))
            elif p["name"] == "EV_CHARGE_PORT_CONNECTED" and p["value"]:
                self.q.put(("start", ts, "charge"))

    def _slog_rx(self):
        s = self._udp(SLOG_PORT)
        while not self.stop.is_set():
            try:
                line = s.recv(2048).decode()
            except socket.timeout:
                continue
            ts = self.clock.now()
            self.stats["qnx-slog2"] += 1
            parts = line.split(None, 5)          # Mon DD HH:MM:SS.mmm proc L msg
            if len(parts) < 6 or ts is None:
                continue
            proc, lvl, msg = parts[3], parts[4], parts[5]
            if lvl in ("W", "E"):
                self.q.put(("event", ts, "log_warning", "warning" if lvl == "W" else "error", "QNX slog2",
                            f"{proc}: {msg}", proc))

    def _diag_poll(self):
        while not self.stop.is_set():
            self.stop.wait(3.0)
            try:
                for code, status in self.gw.read_dtcs():
                    if code not in self.known_dtcs and self.clock.now():
                        self.known_dtcs.add(code)
                        self.q.put(("event", self.clock.now(), "dtc", "warning", "UDS 0x19 0x02 (read DTC by status)",
                                    f"{code} status 0x{status:02X}", code))
                self.stats["uds:0x19 polls"] += 1
            except SafetyViolation:
                pass

    # ---- single writer -----------------------------------------------------
    def _apply(self):
        while not self.stop.is_set() or not self.q.empty():
            try:
                item = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            kind = item[0]
            if kind == "sample":
                self.norm.feed(item[1], item[2])
                self.lat.append((time.perf_counter() - item[3]) * 1000)
            elif kind == "event":
                _, ts, t, sev, src, detail, code = item
                self.norm.event(ts, t, sev, src, detail, code)
            elif kind == "start":
                self.norm.session_start(item[1], item[2])
            elif kind == "end":
                self.norm.session_end(item[1])

    def shutdown(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=3)
        self.norm.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--speed", type=float, default=20.0)
    ap.add_argument("--sessions", type=int, default=1)
    a = ap.parse_args()
    store = Store()
    soc = store.q("SELECT soc_pct FROM signals_1hz WHERE soc_pct IS NOT NULL ORDER BY ts DESC LIMIT 1")
    before = store.q("SELECT count(*) AS n FROM signals_1hz")[0]["n"]
    ing = LiveIngest(store).start()
    print("[vaani] listeners up: CAN/CAN-FD (listen-only), SOME/IP :30509, VHAL :30600, QNX slog2 :30514, "
          "UDS gateway 0x7E0 (read-only)", flush=True)
    t0 = time.time()
    cmd = [sys.executable, "-m", "vaani.sim.emit", "--day", "42", "--speed", str(a.speed), "--sessions",
           str(a.sessions)] + (["--soc", f"{soc[0]['soc_pct']:.1f}"] if soc else [])
    subprocess.run(cmd, check=True)
    time.sleep(1.0)
    ing.shutdown()
    after = store.q("SELECT count(*) AS n FROM signals_1hz")[0]["n"]
    trip = store.q("SELECT trip_id, road_type, start_ts, end_ts, km, wh_per_km, avg_speed FROM trips "
                   "ORDER BY trip_id DESC LIMIT 1")[0]
    lat = sorted(ing.lat)
    print(f"[vaani] ingested in {time.time() - t0:.0f} s wall:")
    for k, v in sorted(ing.stats.items()):
        print(f"    {k:<34} {v:>8,}")
    print(f"    1 Hz rows added                    {after - before:>8,}")
    print(f"    frame -> normaliser latency  p50 {lat[len(lat) // 2]:.2f} ms   p99 {lat[int(len(lat) * .99)]:.2f} ms")
    print(f"[vaani] new trip #{trip['trip_id']}: {trip['road_type']}, {trip['start_ts']:%a %d %b %H:%M} -> "
          f"{trip['end_ts']:%H:%M}, {trip['km']:.1f} km, {trip['wh_per_km']:.0f} Wh/km, avg {trip['avg_speed']:.0f} km/h")
    store.close()


if __name__ == "__main__":
    main()
