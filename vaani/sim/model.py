"""Physics-lite EV simulator that recreates 6 weeks of driving plus scripted faults.

Scenario script (all seeded, fully reproducible):
  * days  0-27  mild weather (~24 degC), heater off
  * days 28-41  cold snap (~11 degC): cabin heater on -> Wh/km up -> range down
  * days 37-39  coolant pump wears: pump current 4.0 A -> 2.3 A (thermal_mgr logs it,
                DTC P1A10 pending)
  * day  39     evening DC fast charge with a weak pump -> module temp >= 55 degC ->
                BMS over-temperature warning (DTC P0A7E), BMS derates charge power
  * day  41     ("yesterday" for the demo) highway trip in rain -> cluster of ADAS
                disengagements reported over SOME/IP
Everything the simulator decides is also written to a ground-truth file, which the
evaluation uses as an independent answer key (never the VAANI database itself).
"""
import datetime as dt
import math

import numpy as np

START = dt.datetime(2026, 10, 30)
DAYS = 42
COLD_DAY = 28
PUMP_WEAR_DAY = 37
OVERTEMP_DAY = 39

G, M, CDA, RHO, CRR = 9.81, 1850.0, 0.62, 1.2, 0.011
ETA_DRIVE, REGEN = 0.90, 0.60
PACK_KWH = 75.0
R_INT = 0.075           # ohm, pack internal resistance
C_PACK = 330_000.0      # J/K, lumped pack heat capacity
K_COOL = 400.0          # W/K, cell->coolant conductance at nominal pump current
NOMINAL_PUMP_A = 4.0
WARN_TEMP = 55.0
ADAS_REASONS = ["driver_override", "lane_markings_lost", "sensor_blocked", "speed_limit_exceeded"]


def day_rng(day, salt=0):
    return np.random.default_rng(1000 * day + salt)


def ambient_at(t):
    d = (t - START).total_seconds() / 86400.0
    day = int(d)
    hour = (d - day) * 24
    base = 24.0 - 13.0 * min(max((d - (COLD_DAY - 1.0)) / 1.5, 0.0), 1.0)
    noise = day_rng(day, 7).normal(0, 1.0)
    return base + noise - 3.0 * math.cos(2 * math.pi * (hour - 15) / 24)


def pump_current_at(t):
    d = (t - START).total_seconds() / 86400.0
    wear = min(max((d - PUMP_WEAR_DAY) / 2.5, 0.0), 1.0)
    return NOMINAL_PUMP_A - 2.0 * wear


def heater_kw_for(ambient, minutes_in):
    base = min(max(0.12 * (20.0 - ambient), 0.0), 2.5)
    return base * (1.6 if minutes_in < 5 else 1.0)


def speed_profile(kind, duration_s, rng, dt_s=1.0):
    """Return speed in m/s at dt_s resolution."""
    n = int(duration_s / dt_s)
    v = np.zeros(n)
    i = 0
    cur = 0.0
    if kind == "city":
        while i < n:
            target = rng.uniform(20, 50) / 3.6
            harsh = rng.random() < 0.015
            while cur < target and i < n:            # accelerate
                cur = min(target, cur + 1.6 * dt_s); v[i] = cur; i += 1
            for _ in range(int(rng.uniform(10, 60) / dt_s)):  # cruise
                if i >= n: break
                cur = max(0.0, cur + rng.normal(0, 0.15) * dt_s); v[i] = cur; i += 1
            dec = 4.2 if harsh else 2.0
            while cur > 0 and i < n:                  # brake
                cur = max(0.0, cur - dec * dt_s); v[i] = cur; i += 1
            for _ in range(int(rng.uniform(8, 40) / dt_s)):   # stopped
                if i >= n: break
                v[i] = 0.0; i += 1
    else:  # highway
        cruise = rng.uniform(88, 108) / 3.6
        while i < n:
            if i * dt_s < 90:
                cur = min(cruise, cur + 1.2 * dt_s)
            elif i * dt_s > duration_s - 60:
                cur = max(0.0, cur - 1.0 * dt_s)
            else:
                cur += (cruise - cur) * 0.01 * dt_s + rng.normal(0, 0.08) * math.sqrt(dt_s)
                if rng.random() < 0.0015 * dt_s:      # traffic slow-down
                    cruise = rng.uniform(55, 75) / 3.6
                elif rng.random() < 0.003 * dt_s and cruise < 80 / 3.6:
                    cruise = rng.uniform(88, 108) / 3.6
            v[i] = max(0.0, cur); i += 1
    return v


class VehicleState:
    def __init__(self):
        self.soc = 88.0
        self.odo = 12_480.0
        self.cell_t = 24.0
        self.cool_t = 24.0


def simulate_session(state, kind, t0, duration_s, rng, dt_s=1.0, charge_peak_kw=0.0, ac=False):
    """Simulate one drive (kind city/highway) or charge (kind charge). Returns dict of arrays."""
    n = int(duration_s / dt_s)
    if kind == "charge":
        v = np.zeros(n)
        if not ac:      # BMS preconditions the pack to >= 30 degC before DC fast charging
            state.cell_t = max(state.cell_t, 32.0)
            state.cool_t = max(state.cool_t, 26.0)
    else:
        v = speed_profile(kind, duration_s, rng, dt_s)
    a = np.gradient(v, dt_s) if n > 1 else np.zeros(n)
    out = {k: np.zeros(n) for k in ["speed_kph", "soc_pct", "pack_v", "pack_a", "power_kw", "cell_temp_max_c",
                                    "coolant_temp_c", "pump_current_a", "heater_kw", "ambient_c", "odometer_km",
                                    "charge_kw", "adas_engaged", "warn_overtemp", "accel"]}
    ts = [t0 + dt.timedelta(seconds=i * dt_s) for i in range(n)]
    derate = False
    adas_on, adas_timer = False, 0.0
    disengage = []
    rain = kind == "highway" and (t0 - START).days == DAYS - 1
    adas_rate = (1 / 300.0) if rain else (1 / 2400.0)       # per second while engaged
    for i in range(n):
        t = ts[i]
        amb = ambient_at(t)
        pump = pump_current_at(t) + rng.normal(0, 0.03)
        heater = heater_kw_for(amb, i * dt_s / 60) if kind != "charge" else 0.0
        vi, ai = v[i], a[i]
        if kind == "charge":
            soc_f = state.soc / 100
            if ac:
                p_batt = -7.0 if state.soc < 95 else 0.0
            else:
                taper = 1.0 if soc_f < 0.5 else max(0.15, 1.0 - (soc_f - 0.5) * 1.8)
                p_batt = -charge_peak_kw * taper
                if derate:
                    p_batt = max(p_batt, -50.0)
                if state.soc >= 90:
                    p_batt = 0.0
            charge_kw = -p_batt
        else:
            f = M * ai + 0.5 * RHO * CDA * vi * vi + CRR * M * G * (1 if vi > 0.1 else 0)
            p_wheel = f * vi / 1000.0
            p_trac = p_wheel / ETA_DRIVE if p_wheel > 0 else p_wheel * REGEN
            cold = 1.0 + 0.006 * max(0.0, 22.0 - amb)
            p_batt = p_trac * cold + 0.35 + heater
            charge_kw = 0.0
        v_oc = 330.0 + 70.0 * state.soc / 100.0
        cur = p_batt * 1000.0 / v_oc
        v_term = v_oc - cur * R_INT
        # thermal
        k = K_COOL * (max(pump, 0.2) / NOMINAL_PUMP_A) ** 3
        heat = cur * cur * R_INT
        q = k * (state.cell_t - state.cool_t)
        state.cell_t += (heat - q) / C_PACK * dt_s
        chiller = 900.0 * (max(pump, 0.2) / NOMINAL_PUMP_A) ** 3
        target_cool = max(amb, 22.0 if kind == "charge" else amb)
        state.cool_t += (q - chiller * (state.cool_t - target_cool)) / 60_000.0 * dt_s
        cell_max = state.cell_t + 2.5
        if cell_max >= WARN_TEMP:
            derate = True
        # energy + distance
        state.soc = min(100.0, max(0.0, state.soc - p_batt * dt_s / 3600.0 / PACK_KWH * 100.0))
        state.odo += vi * dt_s / 1000.0
        # ADAS (highway only, engages above 60 km/h)
        if kind == "highway":
            if not adas_on and vi * 3.6 > 65:
                adas_timer += dt_s
                if adas_timer > 30:
                    adas_on, adas_timer = True, 0.0
            elif adas_on:
                if rng.random() < adas_rate * dt_s:
                    adas_on = False
                    if rain:
                        reason = rng.choice(ADAS_REASONS, p=[0.25, 0.45, 0.25, 0.05])
                    else:
                        reason = rng.choice(ADAS_REASONS, p=[0.55, 0.2, 0.1, 0.15])
                    disengage.append((t, str(reason), vi * 3.6))
                elif vi * 3.6 < 50:
                    adas_on = False
        out["speed_kph"][i] = vi * 3.6
        out["accel"][i] = ai
        out["soc_pct"][i] = state.soc
        out["pack_v"][i] = v_term
        out["pack_a"][i] = cur
        out["power_kw"][i] = p_batt
        out["cell_temp_max_c"][i] = cell_max
        out["coolant_temp_c"][i] = state.cool_t
        out["pump_current_a"][i] = pump
        out["heater_kw"][i] = heater
        out["ambient_c"][i] = amb
        out["odometer_km"][i] = state.odo
        out["charge_kw"][i] = charge_kw
        out["adas_engaged"][i] = 1.0 if adas_on else 0.0
        out["warn_overtemp"][i] = 1.0 if cell_max >= WARN_TEMP else 0.0
    return {"ts": ts, "kind": kind, "signals": out, "adas_disengage": disengage, "rain": rain}


def day_plan(day):
    """List of (kind, start_hour, duration_min, extra) for a day."""
    rng = day_rng(day, 1)
    date = START + dt.timedelta(days=day)
    weekend = date.weekday() >= 5
    plan = []
    if weekend:
        plan.append(("highway", 10 + rng.uniform(0, 1.5), rng.uniform(55, 85), {}))
        plan.append(("charge", 12.5 + rng.uniform(0, 0.5), 30, {"peak": 120.0}))
        plan.append(("city", 16 + rng.uniform(0, 2), rng.uniform(20, 35), {}))
    else:
        plan.append(("city", 8.3 + rng.uniform(0, 0.6), rng.uniform(25, 40), {}))
        if rng.random() < 0.3:
            plan.append(("highway", 13 + rng.uniform(0, 1), rng.uniform(30, 50), {}))
        plan.append(("city", 18.2 + rng.uniform(0, 0.8), rng.uniform(25, 45), {}))
    if day == OVERTEMP_DAY:
        plan.append(("highway", 14.5, 95, {}))
        plan.append(("charge", 17.3, 40, {"peak": 150.0}))
    if day == DAYS - 1:
        plan = [("city", 8.4, 30, {}), ("highway", 11.0, 75, {}), ("city", 18.5, 35, {})]
    plan.sort(key=lambda p: p[1])
    return plan


def dtc_status(t):
    """Diagnostic Event Manager model: list of (code, description, status) active at time t."""
    out = []
    d = (t - START).total_seconds() / 86400.0
    if d >= PUMP_WEAR_DAY + 1.2:
        out.append(("P1A10", "Battery coolant pump current below threshold (manufacturer-specific)", "confirmed"))
    return out
