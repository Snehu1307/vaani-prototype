"""Deterministic slot filling: time windows, signals, aggregations, event types.

Time arithmetic is never left to the language model: both tiers use this parser.
"""
import datetime as dt
import os
import re

from ..signals import SYNONYMS

WORDNUM = {"one": 1, "a": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
           "nine": 9, "ten": 10, "fourteen": 14, "thirty": 30, "couple of": 2, "few": 3}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                          "nov", "dec"])}


def now():
    v = os.environ.get("VAANI_NOW")
    if v:
        return dt.datetime.fromisoformat(v)
    return dt.datetime(2026, 12, 11, 9, 30, 0)


def _day(d):
    return dt.datetime(d.year, d.month, d.day)


def parse_period(q, ref=None):
    """Returns (start, end, label) or None. end is exclusive."""
    ref = ref or now()
    today = _day(ref)
    s = q.lower()
    num = r"(\d+|" + "|".join(sorted(WORDNUM, key=len, reverse=True)) + r")"
    m = re.search(r"(?:last|past|previous|over the last|in the last)\s+" + num + r"\s+(day|week|month)s?", s)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else WORDNUM[m.group(1)]
        days = n * {"day": 1, "week": 7, "month": 30}[m.group(2)]
        return ref - dt.timedelta(days=days), ref, f"last {days} days"
    m = re.search(num + r"\s+(day|week)s?\s+ago", s)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else WORDNUM[m.group(1)]
        d = today - dt.timedelta(days=n * (7 if m.group(2) == "week" else 1))
        return d, d + dt.timedelta(days=1), d.strftime("%a %d %b")
    if "day before yesterday" in s:
        d = today - dt.timedelta(days=2)
        return d, d + dt.timedelta(days=1), d.strftime("%a %d %b")
    if "yesterday" in s or "last night" in s:
        d = today - dt.timedelta(days=1)
        return d, today, "yesterday (" + d.strftime("%a %d %b") + ")"
    if re.search(r"\btoday\b|\bthis morning\b", s):
        return today, ref, "today"
    if re.search(r"\b(last|past|previous) (week|7 days)\b", s):
        return ref - dt.timedelta(days=7), ref, "last 7 days"
    if re.search(r"\bthis week\b", s):
        st = today - dt.timedelta(days=today.weekday())
        return st, ref, "this week"
    if re.search(r"\b(last|past|previous) (fortnight)\b|\btwo weeks\b|\b2 weeks\b", s):
        return ref - dt.timedelta(days=14), ref, "last 14 days"
    if re.search(r"\b(last|past|previous) month\b|\bthis month\b", s):
        return ref - dt.timedelta(days=30), ref, "last 30 days"
    for i, wd in enumerate(WEEKDAYS):
        if re.search(r"\b(on |last )?" + wd + r"\b", s):
            back = (today.weekday() - i) % 7 or 7
            d = today - dt.timedelta(days=back)
            return d, d + dt.timedelta(days=1), d.strftime("%a %d %b")
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d, d + dt.timedelta(days=1), d.strftime("%a %d %b")
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", s) or \
        re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?\b", s)
    if m:
        a, b = m.group(1), m.group(2)
        day, mon = (int(a), MONTHS[b]) if a.isdigit() else (int(b), MONTHS[a])
        year = ref.year if mon <= ref.month else ref.year - 1
        d = dt.datetime(year, mon, day)
        return d, d + dt.timedelta(days=1), d.strftime("%a %d %b")
    if re.search(r"\b(ever|all time|since (i|we) (got|bought)|overall|so far|all data|whole history)\b", s):
        return dt.datetime(2000, 1, 1), ref, "all history"
    return None


COMPOUND = [  # (pattern, signal): phrasings that combine an object with a property
    (r"\b(battery|pack|cell|cells)\b.*\b(hot|warm|temp|temperature|heat|toasty)\b|\b(hot|warm|toasty)\b.*\b(battery|pack|cell)", "cell_temp_max_c"),
    (r"\b(outside|outdoors?|weather|ambient)\b.*\b(hot|warm|cold|chilly|temp|temperature)\b|\b(cold|chilly|freezing)\b.*\b(outside|outdoors?)\b", "ambient_c"),
    (r"\bbattery\b.*\b(level|run|left|drain|drained|low|empty)\b|\bcharge left\b", "soc_pct"),
    (r"\bcharg(er|ing)\b.*\b(power|fast|push|pushed|kw|rate)\b", "charge_kw"),
    (r"\b(fast|quick|quickest|fastest)\b.*\b(drive|drove|go|went)\b|\b(drive|drove|go|went)\b.*\b(fast|quick)", "speed_kph"),
]


def parse_signal(q):
    s = q.lower()
    for pat, key in COMPOUND:
        if re.search(pat, s):
            return key
    best, best_len = None, 0
    for key, words in SYNONYMS.items():
        for w in words:
            if re.search(r"\b" + re.escape(w) + r"\b", s) and len(w) > best_len:
                best, best_len = key, len(w)
    return best


def parse_agg(q):
    s = q.lower()
    if re.search(r"\b(max|maximum|highest|peak|top|hottest|fastest|quickest|strongest|at most|how hot|how fast|how high|how toasty|how warm)\b", s):
        return "max"
    if re.search(r"\b(min|minimum|lowest|coldest|slowest|weakest|at least|how cold|how chilly|how low|how far down)\b", s):
        return "min"
    if re.search(r"\b(total|sum|how much energy)\b", s):
        return "sum"
    if re.search(r"\b(average|avg|mean|typical)\b", s):
        return "avg"
    return None


def parse_event_type(q):
    s = q.lower()
    if re.search(r"adas|disengag|lane.?(keep|assist)|autopilot|driver.?assist|cruise", s):
        return "adas_disengage"
    if re.search(r"over.?heat|over.?temp|overtemperature|too hot|thermal warning|temperature warning", s):
        return "overtemp_warning"
    if re.search(r"\bdtc|fault code|error code|trouble code|diagnostic|check engine|malfunction", s):
        return "dtc"
    if re.search(r"harsh brak|hard brak|sudden brak|emergency brak|braking event|braked hard", s):
        return "harsh_brake"
    if re.search(r"fast.?charg|dc charg|supercharg|charging session|charge session|charging stop", s):
        return "fast_charge"
    if re.search(r"\blog|warning message|slog", s):
        return "log_warning"
    return None


def parse_road(q):
    s = q.lower()
    c, h = "city" in s or "urban" in s or "town" in s, "highway" in s or "motorway" in s or "freeway" in s
    if c and not h:
        return "city"
    if h and not c:
        return "highway"
    return None


def extract(q):
    p = parse_period(q)
    return {"period": p, "signal": parse_signal(q), "agg": parse_agg(q), "event_type": parse_event_type(q),
            "road_type": parse_road(q)}
