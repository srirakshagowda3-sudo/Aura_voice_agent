from __future__ import annotations

import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .dates import WEEKDAYS, parse_time
from .db import Db


def _id() -> str:
    return uuid.uuid4().hex


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate(data: dict) -> None:
    """Fail loudly, with a message a non-developer can act on."""
    for key in ("slug", "name", "timezone", "staff", "services"):
        if not data.get(key):
            raise ValueError(f"Missing required field '{key}'.")
    ZoneInfo(data["timezone"])
    slot = int(data.get("slot_minutes", 30))
    if slot <= 0:
        raise ValueError("slot_minutes must be positive.")

    staff_names = set()
    for s in data["staff"]:
        name = s.get("name")
        if not name:
            raise ValueError("Every staff member needs a name.")
        staff_names.add(name)
        hours = s.get("hours") or {}
        for d in hours.get("days", []):
            if d.lower() not in WEEKDAYS:
                raise ValueError(f"{name}: '{d}' is not a day of the week.")
        start, end = parse_time(hours.get("start", "00:00")), parse_time(hours.get("end", "00:00"))
        if hours.get("days"):
            span = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
            if span <= 0 or span % slot:
                raise ValueError(
                    f"{name}: hours must be a whole number of {slot}-minute slots."
                )
    for svc in data["services"]:
        if svc.get("staff") not in staff_names:
            raise ValueError(f"Service '{svc.get('name')}' names an unknown staff member.")
        if not svc.get("price"):
            raise ValueError(f"Service '{svc.get('name')}' needs a price.")


def load_business(db: Db, data: dict) -> str:
    validate(data)
    with db.tx() as c:
        row = c.one("SELECT id FROM businesses WHERE slug = ?", (data["slug"],))
        fields = (
            data["name"], data["timezone"], data.get("address"),
            int(data.get("slot_minutes", 30)), int(data.get("cancel_window_hours", 2)),
            data.get("greeting"),
        )
        if row:
            bid = row["id"]
            c.execute(
                "UPDATE businesses SET name=?, timezone=?, address=?, slot_minutes=?, "
                "cancel_window_hours=?, greeting=? WHERE id=?",
                (*fields, bid),
            )
        else:
            bid = _id()
            c.execute(
                "INSERT INTO businesses (name, timezone, address, slot_minutes, "
                "cancel_window_hours, greeting, id, slug, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (*fields, bid, data["slug"], _now()),
            )

        staff_ids: dict[str, str] = {}
        for s in data["staff"]:
            r = c.one("SELECT id FROM staff WHERE business_id=? AND name=?", (bid, s["name"]))
            if r:
                sid = r["id"]
                c.execute("UPDATE staff SET description=?, active=1 WHERE id=?",
                          (s.get("description"), sid))
            else:
                sid = _id()
                c.execute("INSERT INTO staff (id, business_id, name, description) VALUES (?,?,?,?)",
                          (sid, bid, s["name"], s.get("description")))
            staff_ids[s["name"]] = sid
            c.execute("DELETE FROM staff_hours WHERE staff_id=? AND business_id=?", (sid, bid))
            hours = s.get("hours") or {}
            for d in hours.get("days", []):
                c.execute(
                    "INSERT INTO staff_hours (id, business_id, staff_id, weekday, start_time, end_time) "
                    "VALUES (?,?,?,?,?,?)",
                    (_id(), bid, sid, WEEKDAYS[d.lower()], hours["start"], hours["end"]),
                )
        _deactivate_missing(c, "staff", bid, list(staff_ids))

        service_names = []
        for svc in data["services"]:
            service_names.append(svc["name"])
            sid = staff_ids[svc["staff"]]
            r = c.one("SELECT id FROM services WHERE business_id=? AND name=?", (bid, svc["name"]))
            if r:
                c.execute(
                    "UPDATE services SET staff_id=?, price_text=?, price_note=?, active=1 WHERE id=?",
                    (sid, svc["price"], svc.get("price_note"), r["id"]),
                )
            else:
                c.execute(
                    "INSERT INTO services (id, business_id, staff_id, name, price_text, price_note) "
                    "VALUES (?,?,?,?,?,?)",
                    (_id(), bid, sid, svc["name"], svc["price"], svc.get("price_note")),
                )
        _deactivate_missing(c, "services", bid, service_names)

        c.execute("DELETE FROM facts WHERE business_id=?", (bid,))
        for f in data.get("faqs", []):
            c.execute("INSERT INTO facts (id, business_id, kind, topic, answer) VALUES (?,?,?,?,?)",
                      (_id(), bid, "faq", f["topic"], f["answer"]))
        for topic in data.get("not_offered", []):
            c.execute("INSERT INTO facts (id, business_id, kind, topic, answer) VALUES (?,?,?,?,?)",
                      (_id(), bid, "not_offered", topic, None))
        for f in data.get("no_info", []):
            c.execute("INSERT INTO facts (id, business_id, kind, topic, answer) VALUES (?,?,?,?,?)",
                      (_id(), bid, "no_info", f["topic"], f.get("answer")))
    return bid


def _deactivate_missing(c, table: str, bid: str, keep_names: list[str]) -> None:
    """Hide rows no longer in the data file (old bookings still point at them)."""
    assert table in ("staff", "services")
    marks = ",".join("?" * len(keep_names))
    c.execute(
        f"UPDATE {table} SET active=0 WHERE business_id=? AND name NOT IN ({marks})",
        (bid, *keep_names),
    )