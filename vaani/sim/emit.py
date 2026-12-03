"""Vehicle emulator: replays the simulator over the emulated in-vehicle networks.

  CAN / CAN-FD   DBC-encoded frames (cantools) at 10 Hz / 1 Hz, + AUTOSAR-style TimeSync frame
  SOME/IP        ADAS service 0x1234, event 0x8001 notifications over UDP (16-byte SOME/IP header)
  Android VHAL   property events (IGNITION_STATE, PERF_VEHICLE_SPEED, ENV_OUTSIDE_TEMPERATURE) as JSON
                 over UDP, standing in for the VHAL gRPC/vsock bridge of a Cuttlefish guest
  QNX slog2      log lines over UDP, as a slog2 forwarder would ship them
  UDS            an ECU that answers ReadDTCInformation (0x19) / ReadDataByIdentifier (0x22)
                 and rejects everything else with NRC 0x7F
    python -m vaani.sim.emit --day 42 --speed 10
"""
import argparse
import datetime as dt
import json
import os
import socket
import struct
import threading
import time

import cantools

from ..canbus import ECU_PORT, Frame, UdpCanRx, UdpCanTx, encode_dtc
from . import model, scenario

DBC = cantools.database.load_file(os.path.join(os.path.dirname(__file__), "vaani_ev.dbc"))
SOMEIP_PORT, VHAL_PORT, SLOG_PORT = 30509, 30600, 30514
VHAL = {"IGNITION_STATE": 0x11400409, "PERF_VEHICLE_SPEED": 0x11600207, "ENV_OUTSIDE_TEMPERATURE": 0x11600703,
        "EV_CHARGE_PORT_CONNECTED": 0x1120030B}
REASON_CODE = {r: i + 1 for i, r in enumerate(model.ADAS_REASONS)}
TIMESYNC_ID = 0x0F0


class BusEmitter:
    def __init__(self, speed=10.0):
        self.can = UdpCanTx()
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.speed = speed
        self.anchor = None            # (sim_time, wall_time)
        self.last_1hz = None
        self.session = 0
        self.dtcs = {}
        self.charge_state = 0
        self.frames = 0
        self.lock = threading.Lock()

    # pacing: sim time -> wall time; idle gaps between sessions are skipped
    def _pace(self, ts):
        now = time.monotonic()
        if self.anchor is None:
            self.anchor = (ts, now)
        target = self.anchor[1] + (ts - self.anchor[0]).total_seconds() / self.speed
        if target > now:
            time.sleep(target - now)

    def _can(self, name, **sig):
        msg = DBC.get_message_by_name(name)
        data = msg.encode(sig, strict=False)
        self.can.send(Frame(msg.frame_id, data, is_fd=msg.length > 8))
        self.frames += 1

    def _timesync(self, ts):
        ms = int(ts.timestamp() * 1000)
        self.can.send(Frame(TIMESYNC_ID, struct.pack("<Q", ms)))

    def _vhal(self, prop, value, ts):
        pkt = {"prop": VHAL[prop], "name": prop, "value": value, "ts": ts.isoformat()}
        self.udp.sendto(json.dumps(pkt).encode(), ("127.0.0.1", VHAL_PORT))

    # ---- sink protocol -------------------------------------------------------
    def session_start(self, ts, kind):
        self.anchor = None
        self._pace(ts)
        self._timesync(ts)
        if kind == "drive":
            self._vhal("IGNITION_STATE", 4, ts)            # VehicleIgnitionState.ON
        else:
            self._vhal("EV_CHARGE_PORT_CONNECTED", True, ts)

    def session_end(self, ts):
        self._timesync(ts)
        self._can("Charger_Status", ChargePower=0, ChargeState=0)
        self._vhal("IGNITION_STATE", 2, ts)                # VehicleIgnitionState.OFF
        time.sleep(0.3)

    def sample(self, ts, v):
        self._pace(ts)
        whole = ts.replace(microsecond=0)
        if whole != self.last_1hz:                         # 1 Hz messages
            self.last_1hz = whole
            self._timesync(ts)
            self._can("Body_Ambient", AmbientTemp=v["ambient_c"])
            cs = 0 if v["charge_kw"] < 0.5 else (2 if v["charge_kw"] > 11 else 1)
            self._can("Charger_Status", ChargePower=v["charge_kw"], ChargeState=cs)
            mods = {f"ModTemp{i}": v["cell_temp_max_c"] - (0 if i == 7 else 1.5 + 0.2 * (i % 5)) for i in range(16)}
            self._can("BMS_ModuleTemps", **mods)
            self._vhal("PERF_VEHICLE_SPEED", round(v["speed_kph"] / 3.6, 3), ts)
            self._vhal("ENV_OUTSIDE_TEMPERATURE", round(v["ambient_c"], 1), ts)
            adas = {"state": int(v["adas_engaged"])}
            self.udp.sendto(someip(0x1234, 0x8002, bytes([adas["state"]])), ("127.0.0.1", SOMEIP_PORT))
        self._can("BMS_Status", SoC=v["soc_pct"], PackVoltage=v["pack_v"], PackCurrent=v["pack_a"],
                  WarnOvertemp=int(v["warn_overtemp"]), WarnDerate=int(v["warn_overtemp"]))
        self._can("Thermal_Status", CoolantTemp=v["coolant_temp_c"], PumpCurrent=v["pump_current_a"],
                  PumpDuty=100 if v["pump_current_a"] < 3.3 else 70, HeaterPower=v["heater_kw"])
        self._can("VCU_Motion", VehicleSpeed=v["speed_kph"], Odometer=v["odometer_km"])

    def adas_event(self, ts, reason, speed):
        payload = struct.pack("<BH", REASON_CODE[reason], int(speed * 10))
        self.udp.sendto(someip(0x1234, 0x8001, payload), ("127.0.0.1", SOMEIP_PORT))

    def log(self, ts, proc, level, msg):
        line = f"{ts.strftime('%b %d %H:%M:%S.%f')[:-3]}  {proc:<12} {level[0]} {msg}"
        self.udp.sendto(line.encode(), ("127.0.0.1", SLOG_PORT))

    def dtc(self, ts, code, desc, status):
        with self.lock:
            self.dtcs[code] = 0x09 if status == "confirmed" else 0x04


_session = [0]


def someip(service, method, payload, msg_type=0x02):
    _session[0] = (_session[0] + 1) & 0xFFFF
    hdr = struct.pack(">HHIHHBBBB", service, method, 8 + len(payload), 0x0000, _session[0], 1, 1, msg_type, 0)
    return hdr + payload


def ecu_responder(emitter, stop):
    """Emulated diagnostic ECU on 0x7E0 -> 0x7E8 (UDS over CAN-FD, single frame)."""
    rx, tx = UdpCanRx(ECU_PORT), UdpCanTx()
    while not stop.is_set():
        f = rx.recv()
        if f is None or f.arbitration_id != 0x7E0:
            continue
        if not f.data:
            continue
        if f.data[0] == 0x00:          # ISO-TP over CAN-FD single frame with escape: [0x00, len, payload...]
            req = f.data[2:2 + f.data[1]]
        else:                          # classic single frame: [0x0N, payload...]
            req = f.data[1:1 + (f.data[0] & 0x0F)]
        if not req:
            continue
        sid = req[0]
        if sid == 0x19 and len(req) >= 3 and req[1] == 0x02:
            with emitter.lock:
                body = b"".join(encode_dtc(c) + bytes([s]) for c, s in emitter.dtcs.items() if s & req[2])
            resp = bytes([0x59, 0x02, 0xFF]) + body
        elif sid == 0x22:
            resp = bytes([0x62]) + req[1:3] + b"VAANI-EV-SIM"
        else:
            resp = bytes([0x7F, sid, 0x11])                # serviceNotSupported
        tx.send(Frame(0x7E8, bytes([0x00, len(resp)]) + resp, is_fd=True))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=int, default=model.DAYS, help="scenario day to replay (42 = 11 Dec, today)")
    ap.add_argument("--speed", type=float, default=10.0)
    ap.add_argument("--sessions", type=int, default=1, help="how many of the day's sessions to replay")
    ap.add_argument("--soc", type=float, default=None)
    a = ap.parse_args()
    em = BusEmitter(a.speed)
    stop = threading.Event()
    threading.Thread(target=ecu_responder, args=(em, stop), daemon=True).start()
    # carry the active DTCs of the history into the ECU's memory
    for code, desc, status in model.dtc_status(model.START + dt.timedelta(days=a.day)):
        em.dtc(None, code, desc, status)
    if a.day > model.OVERTEMP_DAY:
        em.dtc(None, "P0A7E", "", "confirmed")
    plan = model.day_plan(a.day)[:a.sessions]
    orig = model.day_plan
    model.day_plan = lambda d: plan
    st = model.VehicleState()
    if a.soc is not None:
        st.soc = a.soc
    t0 = time.time()
    print(f"[vehicle] replaying day {a.day} ({(model.START + dt.timedelta(days=a.day)).date()}) x{a.speed:g}: "
          f"{', '.join(p[0] for p in plan)}", flush=True)
    scenario.run(em, days=[a.day], dt_s=0.1)
    model.day_plan = orig
    print(f"[vehicle] done: {em.frames:,} CAN frames in {time.time() - t0:.0f} s wall", flush=True)
    time.sleep(1.5)
    stop.set()


if __name__ == "__main__":
    main()
