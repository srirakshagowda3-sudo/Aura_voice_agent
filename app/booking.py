from __future__ import annotations

import difflib
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .dates import WEEKDAY_NAMES, fmt_date, fmt_time, parse_time, resolve_date
from .db import Db, IntegrityError

TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


class BookingError(Exception):
    """A problem the agent should explain to the caller. Never a crash."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def to_dict(self) -> dict:
        return {"ok": False, "error": self.code, "message": self.message, **self.extra}


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(TS_FMT)


def _from_ts(s: str) -> datetime:
    return datetime.strptime(s, TS_FMT).replace(tzinfo=timezone.utc)


def normalise_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) > 10:
        digits = digits[-10:]
    if len(digits) < 7:
        raise BookingError("bad_phone", "I need a valid phone number to make the booking.")
    return digits


def fmt_days(weekdays: list[int]) -> str:
    """[1,3,5] -> 'Tuesday, Thursday and Saturday'; [0..5] -> 'Monday to Saturday'."""
    days = sorted(set(weekdays))
    groups: list[list[int]] = []
    for d in days:
        if groups and d == groups[-1][-1] + 1:
            groups[-1].append(d)
        else:
            groups.append([d])
    parts: list[str] = []
    for g in groups:
        if len(g) >= 3:
            parts.append(f"{WEEKDAY_NAMES[g[0]]} to {WEEKDAY_NAMES[g[-1]]}")
        else:
            parts.extend(WEEKDAY_NAMES[d] for d in g)
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


_NORMALISE = {"color": "colour", "mens": "men", "womens": "women", "woman": "women",
              "womans": "women", "ladies": "women", "gents": "men", "cleanup": "clean up"}


def _tokens(s: str) -> list[str]:
    s = re.sub(r"[-_/]", " ", s.lower().replace("'", ""))
    return [_NORMALISE.get(t, t) for t in re.findall(r"[a-z0-9]+", s)]


class Receptionist:
    """Bound to ONE business. The LLM can never choose a business id."""

    def __init__(self, db: Db, business_id: str, now_fn=None):
        self.db = db
        self.business_id = business_id
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        with db.tx() as c:
            if not c.one("SELECT 1 AS x FROM businesses WHERE id = ?", (business_id,)):
                raise ValueError(f"Unknown business {business_id}")

    @classmethod
    def for_slug(cls, db: Db, slug: str, now_fn=None) -> "Receptionist":
        with db.tx() as c:
            row = c.one("SELECT id FROM businesses WHERE slug = ?", (slug,))
        if not row:
            raise ValueError(f"Unknown business '{slug}'")
        return cls(db, row["id"], now_fn)

    # ------------------------------------------------------------------ helpers
    def _biz(self, c) -> dict:
        return c.one("SELECT * FROM businesses WHERE id = ?", (self.business_id,))

    def _now(self) -> datetime:
        n = self._now_fn()
        return n if n.tzinfo else n.replace(tzinfo=timezone.utc)

    def _today(self, biz: dict) -> date:
        return self._now().astimezone(ZoneInfo(biz["timezone"])).date()

    def _resolve_date(self, biz: dict, text: str) -> date:
        try:
            d = resolve_date(text, self._today(biz))
        except ValueError as exc:
            raise BookingError("bad_date", str(exc)) from exc
        if d < self._today(biz):
            raise BookingError("past_date", f"{fmt_date(d)} has already passed.")
        return d

    def _resolve_time(self, text: str) -> time:
        try:
            return parse_time(text)
        except ValueError as exc:
            raise BookingError("bad_time", str(exc)) from exc

    def _service(self, c, name: str) -> dict:
        rows = c.all(
            "SELECT s.id, s.name, s.price_text, s.price_note, s.staff_id, st.name AS stylist "
            "FROM services s JOIN staff st ON st.id = s.staff_id AND st.business_id = s.business_id "
            "WHERE s.business_id = ? AND s.active = 1 AND st.active = 1 ORDER BY s.name",
            (self.business_id,),
        )
        names = [r["name"] for r in rows]
        q = _tokens(name)
        if not q:
            raise BookingError("service_not_found", "Which service would you like?", services=names)
        for r in rows:
            if _tokens(r["name"]) == q:
                return r
        hits = [r for r in rows if set(q) <= set(_tokens(r["name"]))]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise BookingError(
                "ambiguous_service", f"'{name}' could mean more than one service.",
                options=[h["name"] for h in hits],
            )
        joined = [" ".join(_tokens(n)) for n in names]
        close = difflib.get_close_matches(" ".join(q), joined, n=1, cutoff=0.7)
        if close:
            return rows[joined.index(close[0])]
        raise BookingError(
            "service_not_found", f"We don't have a service called '{name}'.", services=names
        )

    def _window(self, c, staff_id: str, weekday: int):
        w = c.one(
            "SELECT start_time, end_time FROM staff_hours "
            "WHERE business_id = ? AND staff_id = ? AND weekday = ?",
            (self.business_id, staff_id, weekday),
        )
        return (parse_time(w["start_time"]), parse_time(w["end_time"])) if w else None

    def _works_on(self, c, staff_id: str) -> list[int]:
        return [r["weekday"] for r in c.all(
            "SELECT weekday FROM staff_hours WHERE business_id = ? AND staff_id = ? ORDER BY weekday",
            (self.business_id, staff_id))]

    def _free_slots(self, c, biz: dict, svc: dict, d: date) -> list[datetime] | None:
        """Free slot starts for `d`. None = stylist not working that weekday."""
        win = self._window(c, svc["staff_id"], d.weekday())
        if win is None:
            return None
        tz = ZoneInfo(biz["timezone"])
        step = timedelta(minutes=biz["slot_minutes"])
        cur, end = datetime.combine(d, win[0], tz), datetime.combine(d, win[1], tz)
        day_lo = _ts(datetime.combine(d, time(0), tz))
        day_hi = _ts(datetime.combine(d + timedelta(days=1), time(0), tz))
        booked = {r["slot_start"] for r in c.all(
            "SELECT slot_start FROM bookings WHERE business_id = ? AND staff_id = ? "
            "AND slot_start >= ? AND slot_start < ? AND status <> 'cancelled'",
            (self.business_id, svc["staff_id"], day_lo, day_hi))}
        now, out = self._now(), []
        while cur + step <= end:
            if cur > now and _ts(cur) not in booked:
                out.append(cur)
            cur += step
        return out

    def _next_available(self, c, biz, svc, after: date, limit=3, max_days=21) -> list[dict]:
        found = []
        for i in range(1, max_days + 1):
            d = after + timedelta(days=i)
            slots = self._free_slots(c, biz, svc, d)
            if slots:
                found.append({"date": fmt_date(d), "date_iso": d.isoformat(),
                              "slots": [fmt_time(s.time()) for s in slots[:4]]})
                if len(found) == limit:
                    break
        return found

    def _check_slot(self, c, biz, svc, d: date, t: time) -> datetime:
        """Validate a requested slot against hours, grid and clock. Returns its start."""
        tz = ZoneInfo(biz["timezone"])
        win = self._window(c, svc["staff_id"], d.weekday())
        if win is None:
            works = self._works_on(c, svc["staff_id"])
            raise BookingError(
                "stylist_not_working",
                f"{svc['stylist']} is not in on {WEEKDAY_NAMES[d.weekday()]}. "
                f"{svc['stylist']} works {fmt_days(works)}.",
                stylist=svc["stylist"], next_available=self._next_available(c, biz, svc, d),
            )
        step = biz["slot_minutes"]
        mins = lambda x: x.hour * 60 + x.minute  # noqa: E731
        if not (win[0] <= t and mins(t) + step <= mins(win[1]) and (mins(t) - mins(win[0])) % step == 0):
            raise BookingError(
                "outside_hours",
                f"{svc['stylist']} works {fmt_time(win[0])} to {fmt_time(win[1])} on "
                f"{WEEKDAY_NAMES[d.weekday()]}, with slots every {step} minutes.",
                free_slots=[fmt_time(s.time()) for s in (self._free_slots(c, biz, svc, d) or [])],
            )
        start = datetime.combine(d, t, tz)
        if start <= self._now():
            raise BookingError("past_time", "That time has already passed.")
        return start

    def _alternatives(self, svc: dict, d: date) -> dict:
        with self.db.tx() as c:
            biz = self._biz(c)
            same_day = self._free_slots(c, biz, svc, d) or []
            return {
                "same_day_slots": [fmt_time(s.time()) for s in same_day[:6]],
                "next_available": [] if same_day else self._next_available(c, biz, svc, d),
            }

    def _booking_row(self, c, booking_id: str, phone: str) -> dict:
        """Only returns a booking in THIS business AND for THIS phone.
        Same error either way, so callers can't probe which ids exist."""
        row = c.one(
            "SELECT b.*, s.name AS service, s.price_text, st.name AS stylist "
            "FROM bookings b JOIN services s ON s.id = b.service_id "
            "JOIN staff st ON st.id = b.staff_id "
            "WHERE b.id = ? AND b.business_id = ?",
            ((booking_id or "").strip().upper(), self.business_id),
        )
        if not row or row["customer_phone"] != phone:
            raise BookingError("booking_not_found",
                               "I couldn't find a booking matching those details.")
        return row

    def _describe(self, biz: dict, slot_utc: str) -> tuple[str, str]:
        local = _from_ts(slot_utc).astimezone(ZoneInfo(biz["timezone"]))
        return fmt_date(local.date()), fmt_time(local.time())

    # ------------------------------------------------------------- public tools
    def business_info(self) -> dict:
        """Everything the agent may say about the business. Nothing else."""
        with self.db.tx() as c:
            biz = self._biz(c)
            staff = c.all("SELECT id, name, description FROM staff WHERE business_id = ? "
                          "AND active = 1 ORDER BY name", (self.business_id,))
            people, open_days = [], set()
            for s in staff:
                rows = c.all("SELECT weekday, start_time, end_time FROM staff_hours "
                             "WHERE business_id = ? AND staff_id = ? ORDER BY weekday",
                             (self.business_id, s["id"]))
                open_days |= {r["weekday"] for r in rows}
                people.append({
                    "name": s["name"], "does": s["description"],
                    "days": fmt_days([r["weekday"] for r in rows]) or "no regular hours",
                    "hours": (f"{fmt_time(parse_time(rows[0]['start_time']))} to "
                              f"{fmt_time(parse_time(rows[0]['end_time']))}" if rows else None),
                })
            services = c.all(
                "SELECT s.name, s.price_text AS price, s.price_note AS note, st.name AS stylist "
                "FROM services s JOIN staff st ON st.id = s.staff_id "
                "WHERE s.business_id = ? AND s.active = 1 AND st.active = 1 ORDER BY s.name",
                (self.business_id,))
            facts = c.all("SELECT kind, topic, answer FROM facts WHERE business_id = ? ORDER BY topic",
                          (self.business_id,))
            today = self._today(biz)
            now_local = self._now().astimezone(ZoneInfo(biz["timezone"]))
            closed = [WEEKDAY_NAMES[i] for i in range(7) if i not in open_days]
            return {
                "name": biz["name"], "address": biz["address"], "timezone": biz["timezone"],
                "today": fmt_date(today), "current_time": fmt_time(now_local.time()),
                "closed_days": closed,
                "staff": people,
                "services": [{k: v for k, v in s.items() if v} for s in services],
                "faqs": [{"topic": f["topic"], "answer": f["answer"]} for f in facts if f["kind"] == "faq"],
                "not_offered": [f["topic"] for f in facts if f["kind"] == "not_offered"],
                "no_info_on_file": [{"topic": f["topic"], "answer": f["answer"]}
                                    for f in facts if f["kind"] == "no_info"],
                "cancellation_policy": (f"Free cancellation up to {biz['cancel_window_hours']} hours "
                                        "before the appointment."),
                "booking_slot_minutes": biz["slot_minutes"],
            }

    def check_availability(self, service: str, date_text: str) -> dict:
        with self.db.tx() as c:
            biz = self._biz(c)
            svc = self._service(c, service)
            d = self._resolve_date(biz, date_text)
            slots = self._free_slots(c, biz, svc, d)
            base = {"ok": True, "service": svc["name"], "stylist": svc["stylist"],
                    "price": svc["price_text"], "date": fmt_date(d), "date_iso": d.isoformat()}
            if slots is None:
                works = self._works_on(c, svc["staff_id"])
                return {**base, "stylist_working": False, "slots": [],
                        "message": f"{svc['stylist']} is not in on {WEEKDAY_NAMES[d.weekday()]}. "
                                   f"{svc['stylist']} works {fmt_days(works)}.",
                        "next_available": self._next_available(c, biz, svc, d)}
            if not slots:
                return {**base, "stylist_working": True, "slots": [],
                        "message": f"No free slots with {svc['stylist']} on {fmt_date(d)}.",
                        "next_available": self._next_available(c, biz, svc, d)}
            return {**base, "stylist_working": True,
                    "slots": [fmt_time(s.time()) for s in slots]}

    def book(self, service: str, date_text: str, time_text: str, customer_name: str,
             customer_phone: str, call_id: str | None = None) -> dict:
        name = (customer_name or "").strip()
        if not name or len(name) > 80:
            raise BookingError("bad_name", "I need the customer's name to make the booking.")
        phone = normalise_phone(customer_phone)
        t = self._resolve_time(time_text)
        with self.db.tx() as c:
            biz = self._biz(c)
            svc = self._service(c, service)
            d = self._resolve_date(biz, date_text)
            start = self._check_slot(c, biz, svc, d, t)

        booking_id, now = uuid.uuid4().hex[:8].upper(), _ts(self._now())
        try:
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO bookings (id, business_id, staff_id, service_id, slot_start, "
                    "customer_name, customer_phone, status, call_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?, 'confirmed', ?,?,?)",
                    (booking_id, self.business_id, svc["staff_id"], svc["id"], _ts(start),
                     name, phone, call_id, now, now))
        except IntegrityError:
            # Someone else got this slot between our check and our insert.
            raise BookingError(
                "slot_taken", f"Sorry, {fmt_time(t)} on {fmt_date(d)} was just taken.",
                **self._alternatives(svc=svc, d=d)) from None
        return {"ok": True, "booking_id": booking_id, "service": svc["name"],
                "stylist": svc["stylist"], "date": fmt_date(d), "date_iso": d.isoformat(),
                "time": fmt_time(t), "price": svc["price_text"], "customer_name": name}

    def find_my_bookings(self, customer_phone: str) -> dict:
        """Upcoming bookings for THIS phone number in THIS business. Nothing else."""
        phone = normalise_phone(customer_phone)
        with self.db.tx() as c:
            biz = self._biz(c)
            rows = c.all(
                "SELECT b.id, b.slot_start, b.customer_name, s.name AS service, st.name AS stylist "
                "FROM bookings b JOIN services s ON s.id = b.service_id "
                "JOIN staff st ON st.id = b.staff_id "
                "WHERE b.business_id = ? AND b.customer_phone = ? AND b.status = 'confirmed' "
                "AND b.slot_start > ? ORDER BY b.slot_start LIMIT 10",
                (self.business_id, phone, _ts(self._now())))
            out = []
            for r in rows:
                dd, tt = self._describe(biz, r["slot_start"])
                out.append({"booking_id": r["id"], "service": r["service"], "stylist": r["stylist"],
                            "date": dd, "time": tt, "customer_name": r["customer_name"]})
            return {"ok": True, "bookings": out}

    def cancel(self, booking_id: str, customer_phone: str) -> dict:
        phone = normalise_phone(customer_phone)
        with self.db.tx() as c:
            biz = self._biz(c)
            b = self._booking_row(c, booking_id, phone)
            if b["status"] != "confirmed":
                raise BookingError("not_active", "That booking is already cancelled.")
            slot = _from_ts(b["slot_start"])
            hours_before = (slot - self._now()).total_seconds() / 3600
            if hours_before <= 0:
                raise BookingError("already_passed", "That appointment has already passed.")
            n = c.execute(
                "UPDATE bookings SET status = 'cancelled', updated_at = ? "
                "WHERE id = ? AND business_id = ? AND status = 'confirmed'",
                (_ts(self._now()), b["id"], self.business_id)).rowcount
            if n == 0:
                raise BookingError("not_active", "That booking is already cancelled.")
            free = hours_before >= biz["cancel_window_hours"]
            dd, tt = self._describe(biz, b["slot_start"])
        return {"ok": True, "cancelled": True, "service": b["service"], "stylist": b["stylist"],
                "date": dd, "time": tt, "free_cancellation": free,
                "cancellation_policy": f"Free cancellation up to {biz['cancel_window_hours']} hours before.",
                "hours_before_appointment": round(hours_before, 1)}

    def reschedule(self, booking_id: str, customer_phone: str, new_date_text: str,
                   new_time_text: str) -> dict:
        phone = normalise_phone(customer_phone)
        t = self._resolve_time(new_time_text)
        with self.db.tx() as c:
            biz = self._biz(c)
            b = self._booking_row(c, booking_id, phone)
            if b["status"] != "confirmed":
                raise BookingError("not_active", "That booking is cancelled, so it can't be moved.")
            old = _from_ts(b["slot_start"])
            hours_before = (old - self._now()).total_seconds() / 3600
            if hours_before <= 0:
                raise BookingError("already_passed", "That appointment has already passed.")
            svc = self._service(c, b["service"])
            d = self._resolve_date(biz, new_date_text)
            start = self._check_slot(c, biz, svc, d, t)
            if _ts(start) == b["slot_start"]:
                raise BookingError("same_slot", "That is already the booked time.")
        try:
            with self.db.tx() as c:
                n = c.execute(
                    "UPDATE bookings SET slot_start = ?, updated_at = ? "
                    "WHERE id = ? AND business_id = ? AND status = 'confirmed'",
                    (_ts(start), _ts(self._now()), b["id"], self.business_id)).rowcount
                if n == 0:
                    raise BookingError("not_active", "That booking can no longer be moved.")
        except IntegrityError:
            raise BookingError(
                "slot_taken", f"Sorry, {fmt_time(t)} on {fmt_date(d)} was just taken. "
                              "Your original booking is unchanged.",
                **self._alternatives(svc=svc, d=d)) from None
        return {"ok": True, "rescheduled": True, "booking_id": b["id"], "service": b["service"],
                "stylist": b["stylist"], "date": fmt_date(d), "time": fmt_time(t),
                "within_free_cancellation_window_of_old_slot": hours_before >= biz["cancel_window_hours"]}