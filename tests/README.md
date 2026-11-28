# MediSlot mandatory workflow tests

Run locally from the repository root:

```bash
python -m pip install -r requirements-dev.txt
pytest -q tests
```

The CI workflow runs these tests after linting and blocks infrastructure deployment
until they pass. They exercise the production DynamoDB helper functions with Moto
and isolate the reschedule compensation boundary with a controlled database stub.

| Test | Behaviour checked |
|---|---|
| `test_booking_concurrency.py` | 20 concurrent seat claims against capacity 3; exactly 3 claims succeed and the DynamoDB booked count and seat records both equal 3. |
| `test_booking_idempotency.py` | Replaying a completed key returns the first response; reusing the key with a different request body returns HTTP 422. |
| `test_reschedule_compensation.py` | A forced failure after the appointment has moved restores the appointment to the original slot and releases the target seat. |
| `test_waitlist_exclusivity.py` | Three patients wait for one freed seat; only the first receives a live offer and the other two remain waiting. |

These are automated CI tests of the application logic. They do not replace a live-AWS
load test or a deployed end-to-end test against RDS, DynamoDB, EventBridge and Step
Functions. Those should be recorded separately during the final deployment rehearsal.
