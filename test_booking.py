import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from service import ApiError, Service  # noqa: E402


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.svc = Service(os.path.join(self.dir, "test.db"), hold_ttl=120)
        self.org = self.svc.signup("org@x.io", "password123")["id"]
        self.users = [
            self.svc.signup(f"user{i}@x.io", "password123")["id"] for i in range(25)
        ]

    def race(self, fns):
        """Run callables as close to simultaneously as possible. Returns (ok, errors)."""
        barrier = threading.Barrier(len(fns))
        ok, errors = [], []
        lock = threading.Lock()

        def run(fn):
            barrier.wait()
            try:
                r = fn()
                with lock:
                    ok.append(r)
            except ApiError as e:
                with lock:
                    errors.append(e)

        threads = [threading.Thread(target=run, args=(f,)) for f in fns]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return ok, errors

    # G1 --------------------------------------------------------------

    def test_last_seat_race_exactly_one_winner(self):
        ev = self.svc.create_event(self.org, "Last seat", 1)
        ok, errors = self.race(
            [lambda u=u: self.svc.hold(u, ev["id"], 1) for u in self.users]
        )
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(errors), len(self.users) - 1)
        self.assertTrue(all(e.status == 409 for e in errors))
        self.assertEqual(self.svc.get_event(ev["id"])["available"], 0)
        self.assertEqual(self.svc.audit(), [])

    def test_capacity_exact_under_load_with_mixed_sizes(self):
        ev = self.svc.create_event(self.org, "Bus", 7)
        # Six requests for 3 seats each on 7 seats: exactly two can fit (6 seats).
        ok, errors = self.race(
            [lambda u=u: self.svc.hold(u, ev["id"], 3) for u in self.users[:6]]
        )
        self.assertEqual(len(ok), 2)
        view = self.svc.get_event(ev["id"])
        self.assertEqual(view["held"], 6)
        self.assertEqual(view["available"], 1)
        self.assertEqual(self.svc.audit(), [])

    # G2 --------------------------------------------------------------

    def test_expired_hold_releases_seats(self):
        self.svc.hold_ttl = 1
        ev = self.svc.create_event(self.org, "Workshop", 1)
        first = self.svc.hold(self.users[0], ev["id"], 1)
        with self.assertRaises(ApiError) as full:
            self.svc.hold(self.users[1], ev["id"], 1)
        self.assertEqual(full.exception.status, 409)

        time.sleep(1.2)
        second = self.svc.hold(self.users[1], ev["id"], 1)
        self.assertIsNotNone(second)

        with self.assertRaises(ApiError) as late:
            self.svc.confirm(self.users[0], first["id"], "late-key")
        self.assertEqual(late.exception.status, 409)
        self.assertEqual(self.svc.audit(), [])

    # G3 --------------------------------------------------------------

    def test_confirm_is_idempotent(self):
        ev = self.svc.create_event(self.org, "Concert", 5)
        hold = self.svc.hold(self.users[0], ev["id"], 2)
        first = self.svc.confirm(self.users[0], hold["id"], "key-1")
        again = self.svc.confirm(self.users[0], hold["id"], "key-1")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(self.svc.get_event(ev["id"])["booked"], 2)

    def test_concurrent_confirm_retries_create_one_booking(self):
        ev = self.svc.create_event(self.org, "Concert", 5)
        hold = self.svc.hold(self.users[0], ev["id"], 1)
        ok, errors = self.race(
            [lambda: self.svc.confirm(self.users[0], hold["id"], "same-key")] * 8
        )
        self.assertEqual(errors, [])
        self.assertEqual({b["id"] for b in ok}, {ok[0]["id"]})
        view = self.svc.get_event(ev["id"])
        self.assertEqual(view["booked"], 1)
        self.assertEqual(view["held"], 0)
        self.assertEqual(self.svc.audit(), [])

    def test_reusing_key_for_different_hold_is_rejected(self):
        ev = self.svc.create_event(self.org, "Concert", 5)
        h1 = self.svc.hold(self.users[0], ev["id"], 1)
        h2 = self.svc.hold(self.users[0], ev["id"], 1)
        self.svc.confirm(self.users[0], h1["id"], "k")
        with self.assertRaises(ApiError) as e:
            self.svc.confirm(self.users[0], h2["id"], "k")
        self.assertEqual(e.exception.status, 422)

    # G4 --------------------------------------------------------------

    def test_owners_only(self):
        ev = self.svc.create_event(self.org, "Concert", 5)
        alice, bob = self.users[0], self.users[1]
        hold = self.svc.hold(alice, ev["id"], 1)

        with self.assertRaises(ApiError) as e:
            self.svc.confirm(bob, hold["id"], "bob-key")
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(ApiError) as e:
            self.svc.cancel_hold(bob, hold["id"])
        self.assertEqual(e.exception.status, 404)

        booking = self.svc.confirm(alice, hold["id"], "alice-key")
        with self.assertRaises(ApiError) as e:
            self.svc.cancel_booking(bob, booking["id"])
        self.assertEqual(e.exception.status, 404)

        self.assertEqual(self.svc.get_event(ev["id"])["booked"], 1)

    # G5 --------------------------------------------------------------

    def test_cancel_returns_seats_and_books_reconcile(self):
        ev = self.svc.create_event(self.org, "Gig", 6)
        h1 = self.svc.hold(self.users[0], ev["id"], 2)
        h2 = self.svc.hold(self.users[1], ev["id"], 2)
        h3 = self.svc.hold(self.users[2], ev["id"], 2)
        b1 = self.svc.confirm(self.users[0], h1["id"], "a")
        self.svc.cancel_hold(self.users[1], h2["id"])
        self.svc.confirm(self.users[2], h3["id"], "c")
        self.svc.cancel_booking(self.users[0], b1["id"])

        view = self.svc.get_event(ev["id"])
        self.assertEqual(view["held"], 0)
        self.assertEqual(view["booked"], 2)
        self.assertEqual(view["available"], 4)
        self.assertEqual(self.svc.audit(), [])

        # Released seats are bookable again.
        self.assertIsNotNone(self.svc.hold(self.users[3], ev["id"], 4))

    def test_my_activity_lists_only_own_items(self):
        ev = self.svc.create_event(self.org, "Gig", 3)
        self.svc.hold(self.users[0], ev["id"], 1)
        mine = self.svc.my_activity(self.users[1])
        self.assertEqual(mine["holds"], [])
        self.assertEqual(len(self.svc.my_activity(self.users[0])["holds"]), 1)

    def test_validation(self):
        with self.assertRaises(ApiError):
            self.svc.create_event(self.org, "x", 0)
        with self.assertRaises(ApiError):
            self.svc.create_event(self.org, "x", True)
        ev = self.svc.create_event(self.org, "x", 3)
        with self.assertRaises(ApiError):
            self.svc.hold(self.users[0], ev["id"], 0)
        with self.assertRaises(ApiError):
            self.svc.hold(self.users[0], ev["id"], 11)
        with self.assertRaises(ApiError) as e:
            self.svc.hold(self.users[0], 99999, 1)
        self.assertEqual(e.exception.status, 404)

    def test_auth(self):
        token = self.svc.login("user0@x.io", "password123")
        self.assertEqual(self.svc.user_for_token(token), self.users[0])
        with self.assertRaises(ApiError):
            self.svc.login("user0@x.io", "wrong-password")
        with self.assertRaises(ApiError):
            self.svc.user_for_token("nonsense")


if __name__ == "__main__":
    unittest.main()
