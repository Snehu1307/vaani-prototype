"""Signal catalog: one place that maps every source signal to a COVESA VSS name.

The SLM and the query compiler only ever see the short `key` and the VSS path;
raw CAN ids / SOME/IP service ids / VHAL property ids stay inside ingest.
Paths marked overlay=True are VSS-style extensions (not in the VSS 4.x
standard tree), declared the way a VSS overlay file would declare them.
"""

SIGNALS = {
    # key              VSS path                                                    unit   source           overlay
    "speed_kph":       ("Vehicle.Speed",                                            "km/h", "CAN 0x110 / VHAL", False),
    "soc_pct":         ("Vehicle.Powertrain.TractionBattery.StateOfCharge.Displayed", "%",  "CAN 0x101",        False),
    "pack_v":          ("Vehicle.Powertrain.TractionBattery.CurrentVoltage",        "V",    "CAN 0x101",        False),
    "pack_a":          ("Vehicle.Powertrain.TractionBattery.CurrentCurrent",        "A",    "CAN 0x101",        False),
    "power_kw":        ("Vehicle.Powertrain.TractionBattery.CurrentPower",          "kW",   "derived V*I",      False),
    "cell_temp_max_c": ("Vehicle.Powertrain.TractionBattery.CellTemperature.Max",   "degC", "CAN-FD 0x150",     False),
    "coolant_temp_c":  ("Vehicle.Powertrain.TractionBattery.Coolant.Temperature",   "degC", "CAN 0x102",        True),
    "pump_current_a":  ("Vehicle.Powertrain.TractionBattery.Coolant.PumpCurrent",   "A",    "CAN 0x102",        True),
    "heater_kw":       ("Vehicle.Cabin.HVAC.HeaterPower",                           "kW",   "VHAL / CAN 0x102", True),
    "ambient_c":       ("Vehicle.Exterior.AirTemperature",                          "degC", "CAN 0x130",        False),
    "odometer_km":     ("Vehicle.TraveledDistance",                                 "km",   "CAN 0x110",        False),
    "charge_kw":       ("Vehicle.Powertrain.TractionBattery.Charging.ChargePower",  "kW",   "CAN 0x120",        True),
    "adas_engaged":    ("Vehicle.ADAS.LaneKeepingAssist.IsEngaged",                 "bool", "SOME/IP 0x1234",   True),
}

# Signals stored with min/max as well as mean in the 1 Hz table (spikes survive).
MINMAX = ["speed_kph", "power_kw", "cell_temp_max_c", "pack_a"]

# Natural-language synonyms used by the slot filler (Tier 0) and shown to the SLM (Tier 1).
SYNONYMS = {
    "speed_kph": ["speed", "velocity", "how fast"],
    "soc_pct": ["state of charge", "soc", "battery level", "battery percentage", "charge level"],
    "pack_v": ["pack voltage", "battery voltage", "voltage"],
    "pack_a": ["pack current", "battery current", "current draw"],
    "power_kw": ["power", "power draw", "power consumption", "kilowatts"],
    "cell_temp_max_c": ["cell temperature", "battery temperature", "battery temp", "cell temp", "pack temperature"],
    "coolant_temp_c": ["coolant temperature", "coolant temp", "coolant"],
    "pump_current_a": ["pump current", "coolant pump", "pump"],
    "heater_kw": ["heater", "cabin heater", "heating", "hvac"],
    "ambient_c": ["outside temperature", "ambient temperature", "outside temp", "weather", "ambient"],
    "odometer_km": ["odometer", "mileage", "distance travelled"],
    "charge_kw": ["charging power", "charge power", "charge rate", "charging speed"],
}

EVENT_TYPES = {
    "adas_disengage": "ADAS disengagement (SOME/IP ADAS service event)",
    "overtemp_warning": "Battery over-temperature warning (BMS warn flag edge)",
    "dtc": "Diagnostic trouble code (UDS 0x19 read)",
    "harsh_brake": "Harsh braking (decel < -3.5 m/s^2, edge detector)",
    "fast_charge": "DC fast-charge session",
    "log_warning": "QNX slog2 warning line",
}

USABLE_KWH = 72.0


def vss(key):
    return SIGNALS[key][0]


def unit(key):
    return SIGNALS[key][1]
