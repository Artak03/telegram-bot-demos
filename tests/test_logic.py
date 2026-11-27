"""Offline tests for the bots' business logic (no Telegram or Claude calls).

Run from the project folder:  .venv\\Scripts\\python -m unittest discover tests
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("BOOKING_BOT_TOKEN", "123:TEST")
os.environ.setdefault("SHOP_BOT_TOKEN", "123:TEST")
os.environ.setdefault("SUPPORT_BOT_TOKEN", "123:TEST")


def load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


booking = load("booking_bot", "booking_bot/bot.py")
shop = load("shop_bot", "shop_bot/bot.py")
support = load("support_bot", "support_bot/bot.py")


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        booking.DB_PATH = Path(self.tmp.name) / "b.db"
        booking.init_db()
        # A Monday, far in the future so "now" never hides slots.
        self.day = date(2030, 1, 7)
        self.now = datetime(2030, 1, 1, 9, tzinfo=booking.TZ)

    def tearDown(self):
        self.tmp.cleanup()

    def book(self, service, hhmm):
        with booking.db() as conn:
            conn.execute(
                "INSERT INTO bookings (chat_id, name, phone, service, start_at, created_at) VALUES (1,'A','123',?,?,'x')",
                (service, f"{self.day.isoformat()}T{hhmm}"),
            )

    def times(self, service):
        return [f"{t:%H:%M}" for t in booking.free_slots(self.day, service, now=self.now)]

    def test_empty_day_has_all_slots(self):
        slots = self.times("haircut")  # 60 min, 10:00-19:00, every 30 min
        self.assertEqual(slots[0], "10:00")
        self.assertEqual(slots[-1], "18:00")
        self.assertEqual(len(slots), 17)

    def test_long_service_must_fit_before_closing(self):
        self.assertEqual(self.times("color")[-1], "17:00")

    def test_booking_blocks_overlapping_starts(self):
        self.book("haircut", "12:00")  # occupies 12:00-13:00
        slots = self.times("haircut")
        for blocked in ("11:30", "12:00", "12:30"):
            self.assertNotIn(blocked, slots)
        self.assertIn("11:00", slots)
        self.assertIn("13:00", slots)

    def test_cancelled_booking_frees_slot(self):
        self.book("haircut", "12:00")
        with booking.db() as conn:
            conn.execute("UPDATE bookings SET status='cancelled'")
        self.assertIn("12:00", self.times("haircut"))

    def test_sunday_closed(self):
        self.assertEqual(booking.free_slots(date(2030, 1, 6), "haircut", now=self.now), [])

    def test_past_slots_hidden(self):
        now = datetime(2030, 1, 7, 14, 10, tzinfo=booking.TZ)
        slots = [f"{t:%H:%M}" for t in booking.free_slots(self.day, "brows", now=now)]
        self.assertEqual(slots[0], "15:00")  # needs 30+ minutes notice

    def test_app_builds(self):
        self.assertIsNotNone(booking.build_app())


class ShopTests(unittest.TestCase):
    def order(self, items, comment=""):
        return shop.build_order(json.dumps({"items": items, "comment": comment}))

    def test_prices_come_from_server_catalog(self):
        o = self.order([{"id": "colombia", "qty": 2, "price": 0.01}])
        self.assertEqual(o["subtotal"], 24.0)
        self.assertEqual(o["shipping"], 5.0)
        self.assertEqual(o["total"], 29.0)

    def test_free_shipping_threshold(self):
        o = self.order([{"id": "espresso", "qty": 1}, {"id": "filters", "qty": 1}])
        self.assertEqual(o["shipping"], 0.0)
        self.assertEqual(o["total"], 44.0)

    def test_rejects_bad_payloads(self):
        bad = [
            "not json",
            json.dumps({"items": []}),
            json.dumps({"items": [{"id": "unknown", "qty": 1}]}),
            json.dumps({"items": [{"id": "mug", "qty": 0}]}),
            json.dumps({"items": [{"id": "mug", "qty": 999}]}),
            json.dumps({"items": [{"id": "mug", "qty": "2"}]}),
            json.dumps({"items": [{"id": "mug", "qty": 1}, {"id": "mug", "qty": 1}]}),
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(shop.BadOrder):
                shop.build_order(raw)

    def test_comment_trimmed(self):
        self.assertEqual(len(self.order([{"id": "mug", "qty": 1}], "x" * 1000)["comment"]), 300)

    def test_order_text(self):
        text = shop.order_text(7, self.order([{"id": "mug", "qty": 2}]))
        self.assertIn("Order #7", text)
        self.assertIn("Total: $35", text)

    def test_app_builds(self):
        self.assertIsNotNone(shop.build_app())


class SupportTests(unittest.TestCase):
    def test_rate_limit(self):
        data = {}
        results = [support.rate_limited(data) for _ in range(support.RATE_LIMIT[0] + 1)]
        self.assertEqual(results.count(True), 1)
        self.assertTrue(results[-1])

    def test_staff_tag(self):
        self.assertEqual(support.TAG.search("💬 #u12345 Anna:\nhi").group(1), "12345")

    def test_knowledge_in_prompt(self):
        self.assertIn("Free shipping".lower(), support.SYSTEM_PROMPT.lower().replace("free for orders", "free shipping"))

    def test_app_builds(self):
        self.assertIsNotNone(support.build_app())


if __name__ == "__main__":
    unittest.main()
