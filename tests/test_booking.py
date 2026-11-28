from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.booking import BookingError, Receptionist
from app.dates import parse_time, resolve_date
from app.db import Db, IntegrityError
from app.seed import load_business

IST = ZoneInfo("Asia/Kolkata")
DATA = Path(__file__).resolve().parent.parent / "data"
AURA = json.loads((DATA / "aura_salon.json").read_text(encoding="utf-8"))


def ist(y, m, d, hh=0, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=IST).astimezone(timezone.utc)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


OTHER = {
    "slug": "other-salon", "name": "Other Salon", "timezone": "Asia/Kolkata",
    "staff": [{"name": "Meera Iyer", "description": "Haircuts",
               "hours": {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], "start": "10:00", "end": "14:00"}}],
    "services": [{"name": "Haircut (men)", "staff": "Meera Iyer", "price": "Rs 300"}],
}


class Base(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Db(f"sqlite:///{self.path}")
        self.db.init_schema()
        self.aura_id = load_business(self.db, AURA)
        self.clock = Clock(ist(2026, 11, 28, 12, 0))  # Saturday noon
        self.r = Receptionist(self.db, self.aura_id, self.clock)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except (FileNotFoundError, PermissionError):
                pass

    def book(self, service="Facial", d="2026-11-30", t="9:00 AM", name="Asha", phone="9876500001", r=None):
        return (r or self.r).book(service, d, t, name, phone)

    def live_rows(self):
        with self.db.tx() as c:
            return c.all("SELECT * FROM bookings WHERE status <> 'cancelled'")


class TestDates(unittest.TestCase):
    TODAY = date(2026, 11, 28)  # Saturday

    def test_relative_days(self):
        self.assertEqual(resolve_date("tomorrow", self.TODAY), date(2026, 11, 29))
        self.assertEqual(resolve_date("Today", self.TODAY), self.TODAY)

    def test_weekdays(self):
        self.assertEqual(resolve_date("tuesday", self.TODAY), date(2026, 12, 1))
        self.assertEqual(resolve_date("next Tuesday", self.TODAY), date(2026, 12, 1))
        self.assertEqual(resolve_date("saturday", self.TODAY), self.TODAY)
        self.assertEqual(resolve_date("next saturday", self.TODAY), date(2026, 12, 5))

    def test_named_dates(self):
        self.assertEqual(resolve_date("5 December", self.TODAY), date(2026, 12, 5))
        self.assertEqual(resolve_date("jan 3rd", self.TODAY), date(2027, 1, 3))
        self.assertEqual(resolve_date("2026-12-01", self.TODAY), date(2026, 12, 1))

    def test_garbage_and_impossible(self):
        for bad in ("", "someday", "31 february", "2026-13-40"):
            with self.assertRaises(ValueError):
                resolve_date(bad, self.TODAY)

    def test_times(self):
        self.assertEqual(parse_time("4 pm").hour, 16)
        self.assertEqual((parse_time("4:30 PM").hour, parse_time("4:30 PM").minute), (16, 30))
        self.assertEqual(parse_time("16:00").hour, 16)
        self.assertEqual(parse_time("noon").hour, 12)
        self.assertEqual(parse_time("12 am").hour, 0)
        with self.assertRaises(ValueError):
            parse_time("4")


class TestAvailability(Base):
    def test_slots_respect_stylist_hours(self):
        res = self.r.check_availability("Facial", "2026-11-30")
        self.assertEqual(len(res["slots"]), 8)
        self.assertEqual(res["slots"][0], "9:00 AM")
        self.assertEqual(res["slots"][-1], "12:30 PM")

    def test_facial_on_tuesday_offers_next_wed(self):
        res = self.r.check_availability("Facial", "Tuesday")
        self.assertFalse(res["stylist_working"])
        self.assertEqual(res["slots"], [])
        self.assertEqual(res["date_iso"], "2026-12-01")
        self.assertEqual(res["next_available"][0]["date_iso"], "2026-12-02")
        self.assertIn("Monday, Wednesday and Friday", res["message"])

    def test_closed_sunday(self):
        res = self.r.check_availability("Haircut (men)", "tomorrow")
        self.assertFalse(res["stylist_working"])
        self.assertEqual(res["next_available"][0]["date_iso"], "2026-11-30")

    def test_today_hides_past_slots(self):
        res = self.r.check_availability("Haircut (men)", "today")
        self.assertEqual(res["slots"], ["12:30 PM", "1:00 PM", "1:30 PM"])

    def test_past_date_rejected(self):
        with self.assertRaises(BookingError) as cm:
            self.r.check_availability("Facial", "2026-11-20")
        self.assertEqual(cm.exception.code, "past_date")

    def test_booked_slot_disappears_then_returns_on_cancel(self):
        b = self.book()
        self.assertNotIn("9:00 AM", self.r.check_availability("Facial", "2026-11-30")["slots"])
        self.r.cancel(b["booking_id"], "9876500001")
        self.assertIn("9:00 AM", self.r.check_availability("Facial", "2026-11-30")["slots"])

    def test_service_name_matching(self):
        self.assertEqual(self.r.check_availability("hair color", "saturday")["service"], "Hair colour")
        self.assertEqual(self.r.check_availability("mens haircut", "monday")["service"], "Haircut (men)")
        self.assertEqual(self.r.check_availability("clean up", "monday")["service"], "Clean-up")
        with self.assertRaises(BookingError) as cm:
            self.r.check_availability("haircut", "monday")
        self.assertEqual(cm.exception.code, "ambiguous_service")
        self.assertEqual(len(cm.exception.extra["options"]), 2)
        with self.assertRaises(BookingError) as cm:
            self.r.check_availability("nail art", "monday")
        self.assertEqual(cm.exception.code, "service_not_found")


class TestBooking(Base):
    def test_book_happy_path(self):
        b = self.book()
        self.assertTrue(b["ok"])
        self.assertEqual((b["stylist"], b["time"], b["price"]), ("Priya Menon", "9:00 AM", "Rs 1,600"))
        self.assertEqual(len(self.live_rows()), 1)

    def test_rejects_non_working_day_hours_grid_and_past(self):
        cases = [
            (dict(d="2026-12-01"), "stylist_not_working"),
            (dict(t="8:00 AM"), "outside_hours"),
            (dict(t="1:00 PM"), "outside_hours"),
            (dict(t="9:15 AM"), "outside_hours"),
            (dict(service="Haircut (men)", d="today", t="10:00 AM"), "past_time"),
        ]
        for kwargs, code in cases:
            with self.subTest(code=code, **kwargs), self.assertRaises(BookingError) as cm:
                self.book(**kwargs)
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.live_rows(), [])

    def test_same_slot_twice_is_rejected_with_alternatives(self):
        self.book()
        with self.assertRaises(BookingError) as cm:
            self.book(name="Bina", phone="9876500002")
        self.assertEqual(cm.exception.code, "slot_taken")
        self.assertNotIn("9:00 AM", cm.exception.extra["same_day_slots"])
        self.assertEqual(len(self.live_rows()), 1)

    def test_different_stylists_same_time_are_independent(self):
        self.book(service="Facial", d="2026-12-02", t="10:00 AM")
        self.book(service="Haircut (men)", d="2026-12-02", t="10:00 AM",
                  name="Bina", phone="9876500002")
        self.assertEqual(len(self.live_rows()), 2)

    def test_input_validation(self):
        with self.assertRaises(BookingError) as cm:
            self.book(phone="123")
        self.assertEqual(cm.exception.code, "bad_phone")
        with self.assertRaises(BookingError) as cm:
            self.book(name="  ")
        self.assertEqual(cm.exception.code, "bad_name")

    def test_phone_is_normalised(self):
        b = self.book(phone="+91 98765-00001")
        self.assertEqual(self.live_rows()[0]["customer_phone"], "9876500001")
        self.assertEqual(len(self.r.find_my_bookings("09876500001")["bookings"]), 1)
        self.assertTrue(b["ok"])


class TestCancelReschedule(Base):
    def test_cancel_free_vs_late(self):
        self.book(service="Hair spa", d="2026-12-01", t="5:00 PM")
        bid = self.r.find_my_bookings("9876500001")["bookings"][0]["booking_id"]
        self.clock.now = ist(2026, 12, 1, 16, 0)
        res = self.r.cancel(bid, "9876500001")
        self.assertTrue(res["cancelled"])
        self.assertFalse(res["free_cancellation"])

    def test_cancel_exactly_two_hours_is_free(self):
        b = self.book(service="Hair spa", d="2026-12-01", t="5:00 PM")
        self.clock.now = ist(2026, 12, 1, 15, 0)
        self.assertTrue(self.r.cancel(b["booking_id"], "9876500001")["free_cancellation"])

    def test_cancel_wrong_phone_or_unknown_id(self):
        b = self.book()
        for bid, phone in ((b["booking_id"], "9876599999"), ("NOSUCHID", "9876500001")):
            with self.assertRaises(BookingError) as cm:
                self.r.cancel(bid, phone)
            self.assertEqual(cm.exception.code, "booking_not_found")
        self.assertEqual(len(self.live_rows()), 1)

    def test_cannot_cancel_twice(self):
        b = self.book()
        self.r.cancel(b["booking_id"], "9876500001")
        with self.assertRaises(BookingError) as cm:
            self.r.cancel(b["booking_id"], "9876500001")
        self.assertEqual(cm.exception.code, "not_active")

    def test_find_my_bookings_shows_only_my_phone(self):
        self.book(phone="9876500001", name="Asha")
        self.book(t="9:30 AM", phone="9876500002", name="Bina")
        mine = self.r.find_my_bookings("9876500001")["bookings"]
        self.assertEqual([m["customer_name"] for m in mine], ["Asha"])
        self.assertEqual(self.r.find_my_bookings("9111111111")["bookings"], [])

    def test_reschedule_moves_booking_and_frees_old_slot(self):
        b = self.book()
        res = self.r.reschedule(b["booking_id"], "9876500001", "2026-12-02", "11:00 AM")
        self.assertEqual((res["date"], res["time"]), ("Wednesday, 2 December", "11:00 AM"))
        self.assertEqual(len(self.live_rows()), 1)
        self.assertIn("9:00 AM", self.r.check_availability("Facial", "2026-11-30")["slots"])

    def test_reschedule_into_taken_slot_keeps_original(self):
        mine = self.book()
        self.book(t="10:00 AM", name="Bina", phone="9876500002")
        with self.assertRaises(BookingError) as cm:
            self.r.reschedule(mine["booking_id"], "9876500001", "2026-11-30", "10:00 AM")
        self.assertEqual(cm.exception.code, "slot_taken")
        mine_now = self.r.find_my_bookings("9876500001")["bookings"]
        self.assertEqual([(m["date"], m["time"]) for m in mine_now],
                         [("Monday, 30 November", "9:00 AM")])

    def test_reschedule_checks_stylist_days(self):
        b = self.book()
        with self.assertRaises(BookingError) as cm:
            self.r.reschedule(b["booking_id"], "9876500001", "2026-12-01", "10:00 AM")
        self.assertEqual(cm.exception.code, "stylist_not_working")

    def test_reschedule_wrong_phone(self):
        b = self.book()
        with self.assertRaises(BookingError) as cm:
            self.r.reschedule(b["booking_id"], "9876599999", "2026-12-02", "10:00 AM")
        self.assertEqual(cm.exception.code, "booking_not_found")


class TestDoubleBookingConcurrency(Base):
    """The must-pass: many callers, one slot, exactly one winner."""

    N = 25

    def _race(self, fn):
        barrier, results = threading.Barrier(self.N), []
        lock = threading.Lock()

        def worker(i):
            r = Receptionist(self.db, self.aura_id, self.clock)
            barrier.wait()
            try:
                out = fn(r, i)
            except BookingError as exc:
                out = exc.to_dict()
            with lock:
                results.append(out)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.N)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        return results

    def test_concurrent_bookings_same_slot_one_winner(self):
        results = self._race(lambda r, i: r.book(
            "Facial", "2026-11-30", "9:00 AM", f"Caller {i}", f"98765{i:05d}"))
        wins = [x for x in results if x.get("ok")]
        losses = [x for x in results if not x.get("ok")]
        self.assertEqual(len(results), self.N)
        self.assertEqual(len(wins), 1, results)
        self.assertEqual({x["error"] for x in losses}, {"slot_taken"})
        self.assertEqual(len(self.live_rows()), 1)

    def test_concurrent_reschedules_into_same_slot_one_winner(self):
        ids = [self.book(t=f"{9 + i // 2:02d}:{'00' if i % 2 == 0 else '30'}",
                         name=f"C{i}", phone=f"98765{i:05d}")["booking_id"]
               for i in range(8)]
        self.r.cancel(ids[7], "9876500007")
        results = self._race(lambda r, i: r.reschedule(
            ids[i % 7], f"98765{i % 7:05d}", "2026-11-30", "12:30 PM"))
        wins = [x for x in results if x.get("ok")]
        self.assertEqual(len({x["booking_id"] for x in wins}), 1)
        at_1230 = [r for r in self.live_rows() if r["slot_start"].startswith("2026-11-30T07:00")]
        self.assertEqual(len(at_1230), 1)

    def test_database_itself_refuses_duplicates(self):
        """Bypass all application logic: the constraint alone must stop it."""
        self.book()
        with self.db.tx() as c:
            row = c.one("SELECT * FROM bookings")
        with self.assertRaises(IntegrityError):
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO bookings (id, business_id, staff_id, service_id, slot_start, "
                    "customer_name, customer_phone, status, created_at, updated_at) "
                    "VALUES ('RAWDUP', ?, ?, ?, ?, 'X', '9000000000', 'confirmed', 'n', 'n')",
                    (row["business_id"], row["staff_id"], row["service_id"], row["slot_start"]))
        self.assertEqual(len(self.live_rows()), 1)


class TestMultiTenancy(Base):
    def setUp(self):
        super().setUp()
        self.other_id = load_business(self.db, OTHER)
        self.o = Receptionist(self.db, self.other_id, self.clock)

    def test_same_slot_in_two_businesses_is_fine(self):
        self.book(service="Haircut (men)", d="2026-11-30", t="10:00 AM")
        self.o.book("Haircut (men)", "2026-11-30", "10:00 AM", "Zed", "9876500009")
        with self.db.tx() as c:
            self.assertEqual(len(c.all("SELECT 1 FROM bookings")), 2)

    def test_business_info_has_no_cross_leakage(self):
        info = self.o.business_info()
        self.assertEqual(info["name"], "Other Salon")
        text = json.dumps(info)
        for leaked in ("Aura", "Vikram", "Priya", "Park Avenue", "Rs 450"):
            self.assertNotIn(leaked, text)

    def test_cannot_see_or_cancel_other_business_bookings(self):
        b = self.book(service="Haircut (men)", d="2026-11-30", t="10:00 AM")
        self.assertEqual(self.o.find_my_bookings("9876500001")["bookings"], [])
        with self.assertRaises(BookingError) as cm:
            self.o.cancel(b["booking_id"], "9876500001")
        self.assertEqual(cm.exception.code, "booking_not_found")
        self.assertEqual(len(self.live_rows()), 1)

    def test_availability_is_per_business(self):
        self.book(service="Haircut (men)", d="2026-11-30", t="10:00 AM")
        self.assertIn("10:00 AM", self.o.check_availability("Haircut (men)", "2026-11-30")["slots"])
        self.assertNotIn("10:00 AM", self.r.check_availability("Haircut (men)", "2026-11-30")["slots"])

    def test_unknown_service_of_other_business(self):
        with self.assertRaises(BookingError):
            self.o.check_availability("Facial", "2026-11-30")

    def test_database_blocks_cross_tenant_rows(self):
        with self.db.tx() as c:
            staff = c.one("SELECT id FROM staff WHERE business_id = ? LIMIT 1", (self.aura_id,))
            svc = c.one("SELECT id FROM services WHERE business_id = ? LIMIT 1", (self.other_id,))
        with self.assertRaises(IntegrityError):
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO bookings (id, business_id, staff_id, service_id, slot_start, "
                    "customer_name, customer_phone, status, created_at, updated_at) "
                    "VALUES ('XTENANT', ?, ?, ?, '2026-12-05T04:30:00Z', 'X', '9000000000', "
                    "'confirmed', 'n', 'n')", (self.other_id, staff["id"], svc["id"]))


class TestDataOnlyChanges(Base):
    def test_reseed_is_idempotent_and_keeps_bookings(self):
        self.book()
        load_business(self.db, AURA)
        load_business(self.db, AURA)
        self.assertEqual(len(self.live_rows()), 1)
        with self.db.tx() as c:
            self.assertEqual(c.one("SELECT COUNT(*) AS n FROM businesses")["n"], 1)
            self.assertEqual(c.one("SELECT COUNT(*) AS n FROM services")["n"], 7)

    def test_live_change_new_service_and_new_hours(self):
        data = copy.deepcopy(AURA)
        data["services"].append({"name": "Head massage", "staff": "Meera Iyer", "price": "Rs 500"})
        data["staff"][2]["hours"]["days"] = ["Mon", "Tue", "Wed", "Fri"]
        load_business(self.db, data)
        b = self.book(service="Head massage", d="2026-11-30", t="10:00 AM")
        self.assertEqual(b["price"], "Rs 500")
        self.assertTrue(self.r.check_availability("Facial", "2026-12-01")["stylist_working"])
        self.assertIn("Head massage", [s["name"] for s in self.r.business_info()["services"]])

    def test_removed_service_is_hidden_but_old_bookings_survive(self):
        self.book()
        data = copy.deepcopy(AURA)
        data["services"] = [s for s in data["services"] if s["name"] != "Facial"]
        load_business(self.db, data)
        with self.assertRaises(BookingError):
            self.r.check_availability("Facial", "2026-11-30")
        self.assertEqual(len(self.live_rows()), 1)

    def test_bad_data_gives_clear_error(self):
        bad = copy.deepcopy(AURA)
        bad["services"][0]["staff"] = "Nobody"
        with self.assertRaisesRegex(ValueError, "unknown staff"):
            load_business(self.db, bad)
        bad = copy.deepcopy(AURA)
        bad["staff"][0]["hours"]["end"] = "14:10"
        with self.assertRaisesRegex(ValueError, "30-minute slots"):
            load_business(self.db, bad)


class TestBusinessInfo(Base):
    def test_info_matches_brief(self):
        info = self.r.business_info()
        self.assertEqual(info["closed_days"], ["Sunday"])
        vikram = next(s for s in info["staff"] if s["name"] == "Vikram Desai")
        self.assertEqual((vikram["days"], vikram["hours"]),
                         ("Tuesday, Thursday and Saturday", "4:00 PM to 8:00 PM"))
        men = next(s for s in info["services"] if s["name"] == "Haircut (men)")
        self.assertEqual((men["price"], men["stylist"]), ("Rs 450", "Meera Iyer"))
        colour = next(s for s in info["services"] if s["name"] == "Hair colour")
        self.assertEqual(colour["price"], "From Rs 2,800")
        self.assertIn("hair length", colour["note"])
        self.assertIn("nail art", info["not_offered"])
        self.assertEqual(info["no_info_on_file"][0]["topic"], "membership or packages")
        self.assertIn("2 hours", info["cancellation_policy"])
        self.assertEqual(info["address"], "48 Park Avenue, Koramangala, Bengaluru")

    def test_no_contact_details_or_customer_data_in_info(self):
        self.book()
        text = json.dumps(self.r.business_info())
        self.assertNotIn("Asha", text)
        self.assertNotIn("9876500001", text)
        self.assertNotIn("mobile", text.lower())


if __name__ == "__main__":
    unittest.main()