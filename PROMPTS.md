# PROMPTS.md: where the AI was wrong, and what I did about it

This records the mistakes I would have made without checking, and how I fixed them.

1. **Availability check then update (race).** My first sketch read `available`,
   compared it in Python, then wrote the new hold count. Two requests could both
   pass the check. Fix: the seat claim is a single conditional `UPDATE ... WHERE
   capacity-held-booked >= ?`, and success is judged by `rowcount`, not by the
   earlier read. The test `test_last_seat_race_exactly_one_winner` fires 25
   concurrent holds at one seat to prove this.

2. **A CHECK constraint is not enough alone.** I considered relying only on
   `CHECK (held + booked <= capacity)`. That turns an oversell into an
   IntegrityError, which the API would surface as a 500. The conditional update
   comes first, and the CHECK is a backstop.

3. **Rolling back on a 409 would undo expiry.** Lazy expiry happens inside the
   same transaction as the rejected request. Raising an error inside the
   transaction would roll back the sweep, so the expired hold would keep
   counting against capacity until the next sweep. Fix: `ApiError` commits the
   transaction. Every `ApiError` is raised before any seat count changes, so
   committing is safe.

4. **Idempotency keyed only on the key.** A global key would let one user's key
   collide with another's. Fix: the unique constraint is `(user_id, idempotency_key)`,
   and reusing a key for a different hold returns 422.

5. **Ownership checks that leak existence.** A 403 for another user's hold
   confirms the hold exists. I return 404 for both "not yours" and "does not exist".

6. **Idempotent retry checked after the hold expired.** A retry that arrives after
   the TTL should still get the stored booking, not a 409. The idempotency lookup
   runs before the expiry check.

7. **Not yet verified: deployment.** I could not deploy this, create the GitHub
   repository, or fill in the submission form from this environment. Those steps
   need your accounts.
