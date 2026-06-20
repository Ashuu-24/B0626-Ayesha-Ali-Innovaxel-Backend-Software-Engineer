"""
tests.py — Integration tests for all endpoints + concurrency edge cases.

Run:
    python tests.py

Uses only the stdlib (unittest + threading) — no pytest required.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Point the app at a throw-away DB so tests never touch the real one
os.environ.setdefault("TESTING", "1")
TEST_DB = Path(__file__).parent / "test_events.db"

# Monkey-patch the DATABASE_FILE before importing anything else
import database
database.DATABASE_FILE = TEST_DB

from database import init_db
from services import (
    ConflictError,
    NotFoundError,
    ValidationError,
    cancel_registration,
    create_event,
    list_events,
    register_user,
)


def future(days: int = 30) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


class BaseTestCase(unittest.TestCase):
    def setUp(self):
        """Fresh DB for every test."""
        if TEST_DB.exists():
            TEST_DB.unlink()
        init_db()

    def tearDown(self):
        if TEST_DB.exists():
            TEST_DB.unlink()


# ---------------------------------------------------------------------------
# Event creation
# ---------------------------------------------------------------------------

class TestCreateEvent(BaseTestCase):

    def test_create_event_success(self):
        result = create_event("PyCon 2027", 100, future())
        self.assertIn("id", result)
        self.assertGreater(result["id"], 0)

    def test_duplicate_name_raises_conflict(self):
        create_event("PyCon 2027", 100, future())
        with self.assertRaises(ConflictError):
            create_event("PyCon 2027", 50, future())

    def test_list_events_returns_seat_counts(self):
        create_event("Workshop", 10, future())
        events = list_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["available_seats"], 10)
        self.assertEqual(events[0]["total_registrations"], 0)

    def test_filter_upcoming_hides_past_events(self):
        # We can only create future events via the service, so we insert a
        # past event directly into SQLite to test the filter.
        create_event("Future Conf", 10, future())
        conn = sqlite3.connect(str(TEST_DB))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "INSERT INTO events (name, total_seats, event_date) VALUES (?,?,?)",
            ("Past Conf", 5, "2020-01-01T00:00:00.000Z"),
        )
        conn.commit()
        conn.close()

        all_events = list_events()
        upcoming = list_events(filter_upcoming=True)
        self.assertEqual(len(all_events), 2)
        self.assertEqual(len(upcoming), 1)
        self.assertEqual(upcoming[0]["name"], "Future Conf")

    def test_sort_by_date_asc(self):
        create_event("Later", 5, future(60))
        create_event("Sooner", 5, future(10))
        events = list_events(sort_by_date="asc")
        self.assertEqual(events[0]["name"], "Sooner")
        self.assertEqual(events[1]["name"], "Later")

    def test_sort_by_date_desc(self):
        create_event("Sooner", 5, future(10))
        create_event("Later", 5, future(60))
        events = list_events(sort_by_date="desc")
        self.assertEqual(events[0]["name"], "Later")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

class TestRegistration(BaseTestCase):

    def setUp(self):
        super().setUp()
        result = create_event("Test Event", 2, future())
        self.event_id = result["id"]

    def test_register_success(self):
        r = register_user(self.event_id, "Alice")
        self.assertEqual(r["user_name"], "Alice")
        self.assertIn("registered_at", r)

    def test_duplicate_registration_raises_conflict(self):
        register_user(self.event_id, "Alice")
        with self.assertRaises(ConflictError):
            register_user(self.event_id, "Alice")

    def test_full_event_raises_conflict(self):
        register_user(self.event_id, "Alice")
        register_user(self.event_id, "Bob")
        with self.assertRaises(ConflictError) as ctx:
            register_user(self.event_id, "Charlie")
        self.assertIn("fully booked", str(ctx.exception))

    def test_available_seats_decrements_correctly(self):
        register_user(self.event_id, "Alice")
        events = list_events()
        ev = next(e for e in events if e["id"] == self.event_id)
        self.assertEqual(ev["available_seats"], 1)
        self.assertEqual(ev["total_registrations"], 1)

    def test_register_for_unknown_event_raises_not_found(self):
        with self.assertRaises(NotFoundError):
            register_user(9999, "Alice")


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

class TestCancellation(BaseTestCase):

    def setUp(self):
        super().setUp()
        result = create_event("Cancellation Event", 2, future())
        self.event_id = result["id"]
        register_user(self.event_id, "Alice")

    def test_cancel_frees_seat(self):
        cancel_registration(self.event_id, "Alice")
        events = list_events()
        ev = next(e for e in events if e["id"] == self.event_id)
        self.assertEqual(ev["available_seats"], 2)
        self.assertEqual(ev["total_registrations"], 0)

    def test_cancel_nonexistent_raises_not_found(self):
        with self.assertRaises(NotFoundError):
            cancel_registration(self.event_id, "Nobody")

    def test_cancel_twice_raises_conflict(self):
        cancel_registration(self.event_id, "Alice")
        with self.assertRaises(ConflictError):
            cancel_registration(self.event_id, "Alice")

    def test_reregister_after_cancel(self):
        cancel_registration(self.event_id, "Alice")
        r = register_user(self.event_id, "Alice")  # should succeed
        self.assertEqual(r["user_name"], "Alice")

    def test_cancel_opens_seat_for_another_user(self):
        register_user(self.event_id, "Bob")  # now full (2/2)
        with self.assertRaises(ConflictError):
            register_user(self.event_id, "Charlie")  # blocked — full
        cancel_registration(self.event_id, "Alice")  # frees one seat
        r = register_user(self.event_id, "Charlie")   # should now succeed
        self.assertEqual(r["user_name"], "Charlie")


# ---------------------------------------------------------------------------
# Concurrency / race condition tests
# ---------------------------------------------------------------------------

class TestConcurrency(BaseTestCase):
    """
    These tests simulate multiple threads hammering the last seat simultaneously.
    With BEGIN IMMEDIATE transactions, exactly one should succeed.
    """

    def test_overbooking_prevention_last_seat(self):
        """200 threads race for 1 seat — exactly 1 must win."""
        result = create_event("One-Seat Concert", 1, future())
        event_id = result["id"]

        successes = []
        conflicts = []
        errors = []
        lock = threading.Lock()

        def attempt(user_id: int):
            try:
                register_user(event_id, f"User-{user_id}")
                with lock:
                    successes.append(user_id)
            except ConflictError:
                with lock:
                    conflicts.append(user_id)
            except Exception as e:
                with lock:
                    errors.append((user_id, str(e)))

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(200)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        print(
            f"\n  [concurrency] successes={len(successes)} "
            f"conflicts={len(conflicts)} errors={len(errors)}"
        )
        self.assertEqual(len(errors), 0, f"Unexpected errors: {errors}")
        self.assertEqual(
            len(successes),
            1,
            f"Expected exactly 1 success, got {len(successes)}: {successes}",
        )
        self.assertEqual(len(conflicts), 199)

        # Verify the DB agrees
        events = list_events()
        ev = next(e for e in events if e["id"] == event_id)
        self.assertEqual(ev["available_seats"], 0)
        self.assertEqual(ev["total_registrations"], 1)

    def test_concurrent_cancellation_and_registration(self):
        """
        While one thread cancels Alice's seat, 50 others race to claim it.
        Exactly 0 or 1 should win — never negative available_seats.
        """
        result = create_event("Mixed Race", 1, future())
        event_id = result["id"]
        register_user(event_id, "Alice")  # fill the only seat

        successes = []
        lock = threading.Lock()

        def cancel_alice():
            try:
                cancel_registration(event_id, "Alice")
            except Exception:
                pass

        def try_register(uid: int):
            try:
                register_user(event_id, f"Racer-{uid}")
                with lock:
                    successes.append(uid)
            except Exception:
                pass

        threads = [threading.Thread(target=cancel_alice)] + [
            threading.Thread(target=try_register, args=(i,)) for i in range(50)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        events = list_events()
        ev = next(e for e in events if e["id"] == event_id)
        self.assertGreaterEqual(ev["available_seats"], 0, "available_seats went negative!")
        self.assertLessEqual(ev["available_seats"], 1)
        self.assertEqual(
            ev["total_registrations"] + ev["available_seats"],
            1,  # always sums to total_seats
        )


if __name__ == "__main__":
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(unittest.TestLoader().loadTestsFromModule(sys.modules[__name__]))
    sys.exit(0 if result.wasSuccessful() else 1)
