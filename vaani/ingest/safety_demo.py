"""Shows the safety wall: the AI partition can read, never write.

    python -m vaani.ingest.safety_demo
"""
import threading
import time

from ..canbus import Frame, ReadOnlyCan, SafetyViolation
from ..sim.emit import BusEmitter, ecu_responder
from .live import DiagGateway


def main():
    em = BusEmitter()
    em.dtc(None, "P1A10", "", "confirmed")
    em.dtc(None, "P0A7E", "", "confirmed")
    stop = threading.Event()
    threading.Thread(target=ecu_responder, args=(em, stop), daemon=True).start()
    can = ReadOnlyCan()
    gw = DiagGateway()
    resp = {}

    def pump():
        while not stop.is_set():
            f = can.recv()
            if f is not None and f.arbitration_id == 0x7E8:
                gw.responses.put(bytes(f.data[2:2 + f.data[1]]))
    threading.Thread(target=pump, daemon=True).start()
    time.sleep(0.3)

    def attempt(label, fn):
        try:
            r = fn()
            print(f"  ALLOWED  {label:<44} -> {r}")
        except SafetyViolation as e:
            print(f"  BLOCKED  {label:<44} -> {e}")

    print("AI partition -> vehicle, through the safety wall:")
    attempt("UDS 0x19 02 ReadDTCInformation", lambda: gw.read_dtcs())
    attempt("UDS 0x22 F190 ReadDataByIdentifier (VIN)", lambda: gw.request([0x22, 0xF1, 0x90])[3:].decode())
    attempt("UDS 0x14 ClearDiagnosticInformation", lambda: gw.request([0x14, 0xFF, 0xFF, 0xFF]))
    attempt("UDS 0x2E WriteDataByIdentifier", lambda: gw.request([0x2E, 0xF1, 0x90, 0x41]))
    attempt("UDS 0x31 RoutineControl (actuator test)", lambda: gw.request([0x31, 0x01, 0x02, 0x03]))
    attempt("UDS 0x11 ECUReset", lambda: gw.request([0x11, 0x01]))
    attempt("CAN transmit 0x102 Thermal_Status (spoof)", lambda: can.send(Frame(0x102, b"\x00" * 8)))
    print(f"refused before reaching the bus: {len(gw.blocked)} UDS requests + 1 CAN transmit")
    stop.set()


if __name__ == "__main__":
    main()
