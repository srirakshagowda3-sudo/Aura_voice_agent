from __future__ import annotations

import re
from datetime import date, time, timedelta

WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
WEEKDAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}


def resolve_date(text: str, today: date) -> date:
    t = re.sub(r"\s+", " ", (text or "").strip().lower().rstrip(".,"))
    if not t:
        raise ValueError("No date given.")

    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError as exc:
            raise ValueError(f"'{text}' is not a real date.") from exc

    if t in ("today", "tonight"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t in ("day after tomorrow", "day after"):
        return today + timedelta(days=2)

    m = re.fullmatch(r"(?:(this|next) )?([a-z]+)", t)
    if m and m[2] in WEEKDAYS:
        delta = (WEEKDAYS[m[2]] - today.weekday()) % 7
        if m[1] == "next" and delta == 0:
            delta = 7
        return today + timedelta(days=delta)

    day = month = year = None
    m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?(?: of)? ([a-z]+)(?:,? (\d{4}))?", t)
    if m and m[2] in MONTHS:
        day, month, year = int(m[1]), MONTHS[m[2]], m[3]
    else:
        m = re.fullmatch(r"([a-z]+) (\d{1,2})(?:st|nd|rd|th)?(?:,? (\d{4}))?", t)
        if m and m[1] in MONTHS:
            day, month, year = int(m[2]), MONTHS[m[1]], m[3]
    if day is not None:
        try:
            if year:
                return date(int(year), month, day)
            d = date(today.year, month, day)
            return d if d >= today else date(today.year + 1, month, day)
        except ValueError as exc:
            raise ValueError(f"'{text}' is not a real date.") from exc

    raise ValueError(f"Could not understand the date '{text}'.")


def parse_time(text: str) -> time:
    t = (text or "").strip().lower().replace(".", "")
    if t in ("noon", "midday"):
        return time(12, 0)
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    if not m:
        raise ValueError(f"Could not understand the time '{text}'.")
    hour, minute, ampm = int(m[1]), int(m[2] or 0), m[3]
    if minute > 59:
        raise ValueError(f"'{text}' is not a valid time.")
    if ampm:
        if not 1 <= hour <= 12:
            raise ValueError(f"'{text}' is not a valid time.")
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    else:
        if hour > 23:
            raise ValueError(f"'{text}' is not a valid time.")
        if 1 <= hour <= 7 and ":" not in t:
            raise ValueError(f"Is '{text}' AM or PM?")
    return time(hour, minute)


def fmt_time(t: time) -> str:
    """16:00 -> '4:00 PM'"""
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def fmt_date(d: date) -> str:
    """2026-12-01 -> 'Tuesday, 1 December'"""
    return f"{WEEKDAY_NAMES[d.weekday()]}, {d.day} {d.strftime('%B')}"