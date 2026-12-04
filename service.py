"""Booking core for limited-capacity events.

Every seat change happens inside a SQLite write transaction. BEGIN IMMEDIATE
makes writers take the database lock up front, so they run one at a time.
The schema also carries CHECK constraints that refuse any row where
held + booked > capacity, so the database rejects an oversell even if the
application code were wrong. The application's availability check is a fast
path; the constraints are the guarantee.
"""

import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager

HOLD_TTL_SECONDS = 120
MAX_SEATS_PER_HOLD = 10
PBKDF2_ITERATIONS = 100_000


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    email      TEXT UNIQUE NOT NULL,
    pw_hash    TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    held     INTEGER NOT NULL DEFAULT 0 CHECK (held >= 0),
    booked   INTEGER NOT NULL DEFAULT 0 CHECK (booked >= 0),
    -- G1: the database itself refuses an oversell.
    CHECK (held + booked <= capacity)
);

CREATE TABLE IF NOT EXISTS holds (
    id         INTEGER PRIMARY KEY,
    event_id   INTEGER NOT NULL REFERENCES events(id),
    user_id    INTEGER NOT NULL REFERENCES users(id),
    seats      INTEGER NOT NULL CHECK (seats > 0),
    status     TEXT NOT NULL CHECK (status IN ('active','confirmed','released','expired')),
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS holds_event_status ON holds(event_id, status);
CREATE INDEX IF NOT EXISTS holds_user ON holds(user_id);

CREATE TABLE IF NOT EXISTS bookings (
    id              INTEGER PRIMARY KEY,
    event_id        INTEGER NOT NULL REFERENCES events(id),
    user_id         INTEGER NOT NULL REFERENCES users(id),
    hold_id         INTEGER NOT NULL UNIQUE REFERENCES holds(id),
    seats           INTEGER NOT NULL CHECK (seats > 0),
    status          TEXT NOT NULL CHECK (status IN ('confirmed','cancelled')),
    idempotency_key TEXT NOT NULL,
    created_at      REAL NOT NULL,
    -- G3: one stored result per (user, key). A retry hits this row.
    UNIQUE (user_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS bookings_user ON bookings(user_id);
"""


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)


def _check_password(password, stored):
    salt_hex, digest_hex = stored.split("$")
    candidate = _hash_password(password, bytes.fromhex(salt_hex)).hex()
    return hmac.compare_digest(candidate, digest_hex)


def _event_view(r):
    return {
        "id": r["id"],
        "name": r["name"],
        "owner_id": r["owner_id"],
        "capacity": r["capacity"],
        "held": r["held"],
        "booked": r["booked"],
        "available": r["capacity"] - r["held"] - r["booked"],
    }


def _booking_view(r):
    return {
        "id": r["id"],
        "event_id": r["event_id"],
        "hold_id": r["hold_id"],
        "user_id": r["user_id"],
        "seats": r["seats"],
        "status": r["status"],
        "created_at": r["created_at"],
    }


class Service:
    def __init__(self, path, hold_ttl=HOLD_TTL_SECONDS, clock=time.time):
        self.path = path
        self.hold_ttl = hold_ttl
        self.clock = clock
        c = sqlite3.connect(path, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        c.close()

    # ------------------------------------------------------------------ infra

    def _connect(self):
        c = sqlite3.connect(
            self.path, timeout=10, isolation_level=None, check_same_thread=False
        )
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    @contextmanager
    def _tx(self):
        """Write transaction. Takes the write lock immediately.

        ApiError is raised only before any seat count changes, so it commits.
        That keeps lazy expiry sweeps that ran earlier in the transaction.
        Any other exception rolls back.
        """
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except ApiError:
                c.execute("COMMIT")
                raise
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")
        finally:
            c.close()

    # --------------------------------------------------------------- expiry (G2)

    def _sweep_event(self, c, event_id, now):
        expired = c.execute(
            "SELECT id, seats FROM holds "
            "WHERE event_id=? AND status='active' AND expires_at<=?",
            (event_id, now),
        ).fetchall()
        for h in expired:
            c.execute("UPDATE holds SET status='expired' WHERE id=?", (h["id"],))
            c.execute(
                "UPDATE events SET held=held-? WHERE id=?", (h["seats"], event_id)
            )

    def _sweep_all(self, c, now):
        ids = [
            r["event_id"]
            for r in c.execute(
                "SELECT DISTINCT event_id FROM holds "
                "WHERE status='active' AND expires_at<=?",
                (now,),
            ).fetchall()
        ]
        for event_id in ids:
            self._sweep_event(c, event_id, now)

    def sweep_expired(self):
        """Background sweeper entry point. Lazy expiry on each write also works."""
        with self._tx() as c:
            self._sweep_all(c, self.clock())

    # ------------------------------------------------------------- accounts

    def signup(self, email, password):
        email = email.strip().lower() if isinstance(email, str) else ""
        if "@" not in email or not isinstance(password, str) or len(password) < 8:
            raise ApiError(400, "need an email and a password of at least 8 characters")
        salt = secrets.token_bytes(16)
        stored = salt.hex() + "$" + _hash_password(password, salt).hex()
        try:
            with self._tx() as c:
                cur = c.execute(
                    "INSERT INTO users(email, pw_hash, created_at) VALUES (?,?,?)",
                    (email, stored, self.clock()),
                )
                uid = cur.lastrowid
        except sqlite3.IntegrityError:
            raise ApiError(409, "email already registered")
        return {"id": uid, "email": email}

    def login(self, email, password):
        if not isinstance(email, str) or not isinstance(password, str):
            raise ApiError(401, "invalid credentials")
        c = self._connect()
        try:
            row = c.execute(
                "SELECT id, pw_hash FROM users WHERE email=?",
                (email.strip().lower(),),
            ).fetchone()
        finally:
            c.close()
        if row is None or not _check_password(password, row["pw_hash"]):
            raise ApiError(401, "invalid credentials")
        token = secrets.token_urlsafe(32)
        with self._tx() as c:
            c.execute(
                "INSERT INTO sessions(token, user_id, created_at) VALUES (?,?,?)",
                (token, row["id"], self.clock()),
            )
        return token

    def user_for_token(self, token):
        c = self._connect()
        try:
            row = c.execute(
                "SELECT user_id FROM sessions WHERE token=?", (token,)
            ).fetchone()
        finally:
            c.close()
        if row is None:
            raise ApiError(401, "not signed in")
        return row["user_id"]

    # --------------------------------------------------------------- events

    def create_event(self, owner_id, name, capacity):
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ApiError(400, "name is required (max 200 characters)")
        if not _is_int(capacity) or not 1 <= capacity <= 1_000_000:
            raise ApiError(400, "capacity must be a whole number from 1 to 1,000,000")
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO events(name, owner_id, capacity) VALUES (?,?,?)",
                (name.strip(), owner_id, capacity),
            )
            event_id = cur.lastrowid
        return self.get_event(event_id)

    def get_event(self, event_id):
        with self._tx() as c:
            self._sweep_event(c, event_id, self.clock())
            row = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                raise ApiError(404, "event not found")
            return _event_view(row)

    def list_events(self):
        with self._tx() as c:
            self._sweep_all(c, self.clock())
            rows = c.execute("SELECT * FROM events ORDER BY id").fetchall()
            return [_event_view(r) for r in rows]

    # ---------------------------------------------------------------- holds

    def hold(self, user_id, event_id, seats):
        if not _is_int(seats) or not 1 <= seats <= MAX_SEATS_PER_HOLD:
            raise ApiError(400, f"seats must be a whole number from 1 to {MAX_SEATS_PER_HOLD}")
        with self._tx() as c:
            now = self.clock()
            self._sweep_event(c, event_id, now)
            # G1: conditional update. Succeeds only if the seats still fit.
            cur = c.execute(
                "UPDATE events SET held=held+? "
                "WHERE id=? AND capacity-held-booked >= ?",
                (seats, event_id, seats),
            )
            if cur.rowcount != 1:
                exists = c.execute(
                    "SELECT 1 FROM events WHERE id=?", (event_id,)
                ).fetchone()
                if exists is None:
                    raise ApiError(404, "event not found")
                raise ApiError(409, "not enough seats left")
            expires = now + self.hold_ttl
            cur = c.execute(
                "INSERT INTO holds(event_id, user_id, seats, status, expires_at, created_at) "
                "VALUES (?,?,?,'active',?,?)",
                (event_id, user_id, seats, expires, now),
            )
            return {
                "id": cur.lastrowid,
                "event_id": event_id,
                "seats": seats,
                "status": "active",
                "expires_at": expires,
                "ttl_seconds": self.hold_ttl,
            }

    def cancel_hold(self, user_id, hold_id):
        with self._tx() as c:
            hold = c.execute("SELECT * FROM holds WHERE id=?", (hold_id,)).fetchone()
            if hold is None or hold["user_id"] != user_id:  # G4
                raise ApiError(404, "hold not found")
            self._sweep_event(c, hold["event_id"], self.clock())
            hold = c.execute("SELECT * FROM holds WHERE id=?", (hold_id,)).fetchone()
            if hold["status"] != "active":
                raise ApiError(409, f"hold is already {hold['status']}")
            c.execute("UPDATE holds SET status='released' WHERE id=?", (hold_id,))
            c.execute(
                "UPDATE events SET held=held-? WHERE id=?",
                (hold["seats"], hold["event_id"]),
            )
            return {"id": hold_id, "status": "released"}

    # ------------------------------------------------------------- bookings

    def confirm(self, user_id, hold_id, idem_key):
        if not isinstance(idem_key, str) or not idem_key or len(idem_key) > 128:
            raise ApiError(400, "Idempotency-Key header is required (max 128 characters)")
        with self._tx() as c:
            # G3: a retry with the same key returns the stored booking.
            prior = c.execute(
                "SELECT * FROM bookings WHERE user_id=? AND idempotency_key=?",
                (user_id, idem_key),
            ).fetchone()
            if prior is not None:
                if prior["hold_id"] != hold_id:
                    raise ApiError(422, "this idempotency key was used for a different hold")
                return _booking_view(prior)

            hold = c.execute("SELECT * FROM holds WHERE id=?", (hold_id,)).fetchone()
            if hold is None or hold["user_id"] != user_id:  # G4
                raise ApiError(404, "hold not found")
            self._sweep_event(c, hold["event_id"], self.clock())
            hold = c.execute("SELECT * FROM holds WHERE id=?", (hold_id,)).fetchone()
            if hold["status"] != "active":
                raise ApiError(409, f"hold is {hold['status']} and can no longer be confirmed")

            c.execute("UPDATE holds SET status='confirmed' WHERE id=?", (hold_id,))
            c.execute(
                "UPDATE events SET held=held-?, booked=booked+? WHERE id=?",
                (hold["seats"], hold["seats"], hold["event_id"]),
            )
            cur = c.execute(
                "INSERT INTO bookings(event_id, user_id, hold_id, seats, status, "
                "idempotency_key, created_at) VALUES (?,?,?,?,'confirmed',?,?)",
                (
                    hold["event_id"],
                    user_id,
                    hold_id,
                    hold["seats"],
                    idem_key,
                    self.clock(),
                ),
            )
            row = c.execute(
                "SELECT * FROM bookings WHERE id=?", (cur.lastrowid,)
            ).fetchone()
            return _booking_view(row)

    def cancel_booking(self, user_id, booking_id):
        with self._tx() as c:
            b = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if b is None or b["user_id"] != user_id:  # G4
                raise ApiError(404, "booking not found")
            if b["status"] != "confirmed":
                raise ApiError(409, f"booking is already {b['status']}")
            c.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
            c.execute(
                "UPDATE events SET booked=booked-? WHERE id=?",
                (b["seats"], b["event_id"]),
            )
            row = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            return _booking_view(row)

    def my_activity(self, user_id):
        with self._tx() as c:
            self._sweep_all(c, self.clock())
            holds = [
                dict(r)
                for r in c.execute(
                    "SELECT id, event_id, seats, status, expires_at, created_at "
                    "FROM holds WHERE user_id=? ORDER BY id DESC",
                    (user_id,),
                ).fetchall()
            ]
            bookings = [
                _booking_view(r)
                for r in c.execute(
                    "SELECT * FROM bookings WHERE user_id=? ORDER BY id DESC",
                    (user_id,),
                ).fetchall()
            ]
        return {"holds": holds, "bookings": bookings}

    # ---------------------------------------------------------------- audit (G5)

    def audit(self):
        """Return a list of mismatches. An empty list means the books reconcile."""
        problems = []
        with self._tx() as c:
            self._sweep_all(c, self.clock())
            for ev in c.execute("SELECT * FROM events").fetchall():
                active = c.execute(
                    "SELECT COALESCE(SUM(seats),0) FROM holds "
                    "WHERE event_id=? AND status='active'",
                    (ev["id"],),
                ).fetchone()[0]
                confirmed = c.execute(
                    "SELECT COALESCE(SUM(seats),0) FROM bookings "
                    "WHERE event_id=? AND status='confirmed'",
                    (ev["id"],),
                ).fetchone()[0]
                if active != ev["held"]:
                    problems.append(f"event {ev['id']}: held={ev['held']} but active holds={active}")
                if confirmed != ev["booked"]:
                    problems.append(f"event {ev['id']}: booked={ev['booked']} but confirmed={confirmed}")
                if ev["held"] + ev["booked"] > ev["capacity"]:
                    problems.append(f"event {ev['id']}: oversold")
        return problems
