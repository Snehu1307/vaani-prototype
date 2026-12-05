"""CAN transport + the safety wall's CAN side.

VAANI_CAN=udp       (default) frames tunnelled over UDP on loopback, cannelloni-style, so the
                    demo runs in any container/VM without kernel vcan support.
VAANI_CAN=socketcan uses python-can on a real interface (Raspberry Pi + MCP2518FD HAT: can0),
                    opened with receive_own_messages=False; VAANI never transmits on it.
Either way the AI side only ever gets a ReadOnlyCan object: send() is not available.
"""
import os
import socket
import struct

HDR = struct.Struct("<IBBd")      # can_id, flags (1=FD, 2=extended), length, sender timestamp (unused by VAANI)
VEHICLE_PORT = int(os.environ.get("VAANI_CAN_PORT", "20000"))     # vehicle bus -> listeners
ECU_PORT = int(os.environ.get("VAANI_ECU_PORT", "20001"))         # diagnostic requests -> ECU


class SafetyViolation(Exception):
    pass


class Frame:
    __slots__ = ("arbitration_id", "data", "is_fd")

    def __init__(self, arbitration_id, data, is_fd=False):
        self.arbitration_id, self.data, self.is_fd = arbitration_id, bytes(data), is_fd


class UdpCanTx:
    """Vehicle side (simulator / ECUs): broadcast frames to every listener port."""

    def __init__(self, ports=(VEHICLE_PORT,)):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ports = ports

    def send(self, frame, ts=0.0):
        pkt = HDR.pack(frame.arbitration_id, 1 if frame.is_fd else 0, len(frame.data), ts) + frame.data
        for p in self.ports:
            self.s.sendto(pkt, ("127.0.0.1", p))


class UdpCanRx:
    def __init__(self, port=VEHICLE_PORT, timeout=0.5):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", port))
        self.s.settimeout(timeout)

    def recv(self):
        try:
            pkt = self.s.recv(128)
        except socket.timeout:
            return None
        cid, flags, n, _ = HDR.unpack_from(pkt)
        return Frame(cid, pkt[HDR.size:HDR.size + n], bool(flags & 1))


class ReadOnlyCan:
    """What the AI partition gets. Listen-only by construction: there is no transmit path."""

    def __init__(self):
        mode = os.environ.get("VAANI_CAN", "udp")
        if mode == "socketcan":
            import can
            self._bus = can.Bus(interface="socketcan", channel=os.environ.get("VAANI_CAN_IF", "can0"), fd=True,
                                receive_own_messages=False)
            self._rx = lambda: self._bus.recv(0.5)
        else:
            self._bus = UdpCanRx()
            self._rx = self._bus.recv

    def recv(self):
        return self._rx()

    def send(self, *a, **k):
        raise SafetyViolation("CAN transmit is blocked: the AI partition is listen-only")


def encode_dtc(code):
    """'P0A7E' -> 3 bytes (ISO 14229 / SAE J2012 2-byte DTC + failure-type byte)."""
    sys_bits = {"P": 0, "C": 1, "B": 2, "U": 3}[code[0]]
    hi = (sys_bits << 6) | (int(code[1], 16) << 4) | int(code[2], 16)
    return bytes([hi, int(code[3:5], 16), 0x00])


def decode_dtc(b):
    sys_c = "PCBU"[b[0] >> 6]
    return f"{sys_c}{(b[0] >> 4) & 0x3:X}{b[0] & 0xF:X}{b[1]:02X}"
