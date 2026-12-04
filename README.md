# Limited-capacity booking backend

A JSON API for events with a fixed number of seats. Users place short-lived
holds, then confirm them into bookings. Standard library only (Python 3.11+),
SQLite storage.

## Run

    python3 app/server.py                 # http://localhost:8000
    PORT=8080 DB_PATH=./dev.db python3 app/server.py
    python3 -m unittest discover -s tests -v

Docker: `docker build -t booking . && docker run -p 8000:8000 -v booking-data:/data booking`

## API

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | /signup | - | `{email, password}` (password 8+ chars) |
| POST | /login | - | returns `{token}` |
| POST | /events | Bearer | `{name, capacity}` |
| GET | /events | Bearer | list with live `available` |
| GET | /events/{id} | Bearer | one event |
| POST | /events/{id}/holds | Bearer | `{seats}` (1-10), returns `expires_at` (TTL 120s) |
| POST | /holds/{id}/confirm | Bearer | **requires `Idempotency-Key` header** |
| POST | /holds/{id}/cancel | Bearer | releases the seats |
| POST | /bookings/{id}/cancel | Bearer | returns the seats |
| GET | /me | Bearer | own holds and bookings |

Errors are `{"error": "..."}` with 400, 401, 404, 409 (no seats / wrong state),
or 422 (idempotency key reused for another hold).

## How each guarantee is enforced

- **G1 No oversell.** Every seat change runs in a `BEGIN IMMEDIATE` transaction,
  so writers are serialised by SQLite's lock. The hold is a conditional update,
  `UPDATE events SET held=held+? WHERE capacity-held-booked >= ?`, and it only
  counts when `rowcount == 1`. The schema also has `CHECK (held + booked <= capacity)`,
  so the database refuses an oversell even if application code were wrong.
- **G2 Holds release themselves.** Expired holds are swept lazily inside every
  write and read, and a background thread sweeps every 5 seconds. Swept holds
  decrement `held` in the same transaction.
- **G3 Idempotent confirm.** `bookings` has `UNIQUE (user_id, idempotency_key)`.
  A retry finds the stored booking and returns it. Reusing a key for a different
  hold returns 422.
- **G4 Owners only.** Confirm, cancel-hold and cancel-booking check `user_id`
  server-side and return 404 for anyone else, so ids are not leaked.
- **G5 Books reconcile.** `available = capacity - held - booked`, where `held`
  and `booked` are maintained in the same transactions as the holds and bookings.
  `Service.audit()` recomputes both from the rows, and the tests assert that the
  result is empty after every race test.

## Limits of this version

- SQLite on one machine. Writes are serialised, which is correct but caps
  throughput. A multi-node deployment would need Postgres with the same
  conditional-update pattern and a `SERIALIZABLE` or row-lock strategy.
- Passwords use PBKDF2-SHA256 at 100k iterations. Sessions are opaque bearer tokens with no expiry.
- No rate limiting. A production deployment should add it in front of `/holds`.
