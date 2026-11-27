"""Offer Expiry Lambda (scheduled job, architecture box 7).

A waitlist hold offer lasts CONFIG_WAITLIST_HOLD_MINUTES (15). This job ends
the ones that ran out, so the seat they hold goes to the next patient. DynamoDB
TTL only cleans old items up and cannot drive a state change, so two things
start this job:

    {"offerId": "<id>"}   the one-time schedule made when the offer was issued
                          (EventBridge Scheduler, runs just after the expiry)
    {}                    the recurring sweeper (every minute): finds every
                          PENDING offer past its time. Catches an offer whose
                          one-time schedule was lost or fired early.

Expiring an offer is one DynamoDB transaction (offer PENDING -> EXPIRED and
heldCount - 1 on the slot), so running it twice, or both triggers at once,
gives the seat back once. Then WaitlistOfferExpired is published (the patient
is told) and SlotSeatFreed, which makes the Waitlist Processor offer the seat to
the next patient in line. Both are safe to repeat: the notification has a
dispatch key per offer, and the processor only holds seats that are free.
"""

import time

from boto3.dynamodb.conditions import Attr

from medislot_common import config, events, logs, waitlist


def expire(offer_id):
    """Expire one offer if it is due. Returns True if it was expired now."""
    closed = waitlist.close_offer(offer_id, waitlist.EXPIRED, require_past_expiry=True)
    if not closed:
        return False
    doctor_id = closed["slotId"].partition("#")[0]
    logs.metric("OffersExpired")
    logs.info("hold offer expired", offerId=offer_id, slotId=closed["slotId"], patientId=closed["patientId"])
    events.publish(
        (events.OFFER_EXPIRED, {
            "offerId": offer_id,
            "slotId": closed["slotId"],
            "doctorId": doctor_id,
            "patientId": closed["patientId"],
            "startUtc": closed["slotId"].partition("#")[2],
            "expiredAt": int(closed["expiresAt"]),
        }),
        (events.SEAT_FREED, {"slotId": closed["slotId"], "doctorId": doctor_id, "seatsFreed": 1,
                             "reason": "offer-expired"}),
    )
    return True


def due_offer_ids(now):
    table = config.table(waitlist.OFFERS)
    ids, start_key = [], None
    while True:
        arguments = {
            "FilterExpression": Attr("status").eq(waitlist.PENDING) & Attr("expiresAt").lte(now),
            "ProjectionExpression": "offerId",
        }
        if start_key:
            arguments["ExclusiveStartKey"] = start_key
        page = table.scan(**arguments)
        ids.extend(item["offerId"] for item in page.get("Items", []))
        start_key = page.get("LastEvaluatedKey")
        if not start_key:
            return ids


def lambda_handler(event, context):
    event = event or {}
    run_id = getattr(context, "aws_request_id", "local")
    logs.set_correlation_id(f"offer-expiry-{run_id}", run_id)
    if event.get("offerId"):
        logs.set_context(offerId=event["offerId"])
        expired = expire(event["offerId"])
        logs.info("offer expiry finished", expired=expired)
        return {"expired": 1 if expired else 0}

    due = due_offer_ids(int(time.time()))
    expired, failed = 0, []
    for offer_id in due:
        try:
            expired += 1 if expire(offer_id) else 0
        except Exception:  # noqa: BLE001 - one bad offer must not stop the others
            logs.exception("offer could not be expired", offerId=offer_id)
            failed.append(offer_id)
    logs.info("offer expiry sweep finished", due=len(due), expired=expired, failed=len(failed))
    if failed:
        raise RuntimeError(f"{len(failed)} offer(s) could not be expired")  # the scheduler's retry runs the sweep again
    return {"due": len(due), "expired": expired}
