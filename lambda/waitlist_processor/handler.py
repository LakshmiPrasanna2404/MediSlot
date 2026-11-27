"""Waitlist Processor Lambda (architecture box 8: events and notifications).

Triggered by the EventBridge rule on SlotSeatFreed (published by cancel, slot
cancel, reschedule, a declined or expired offer, and a waitlist join that finds
a free seat). For the slot in the event it issues hold offers, one per free
seat, to the patients at the front of the queue:

    1. hold a seat    heldCount + 1 under the booking engine's optimistic
                      version check (medislot_common.waitlist.hold_seat). No
                      free seat: stop. The seat is now invisible to booking.
    2. next in line   the first WAITING entry in queue order (LSI_QueueOrder),
                      flipped to OFFERED only if it is still WAITING.
    3. the offer      a PENDING hold-offers item that expires after
                      CONFIG_WAITLIST_HOLD_MINUTES (15), a one-time schedule
                      that expires it on time, and WaitlistOfferIssued.

Exclusivity comes from step 1: a seat is held once. Two events for the same
freed seat, or two Lambdas running at once, find the second time that no free
seat is left and issue nothing. If a step after the hold fails, the hold is
released, so no seat stays held without an offer.

Safe to run twice for the same event.
"""

import time
import uuid
from datetime import UTC, datetime

from botocore.exceptions import ClientError

from medislot_common import appointments, config, events, logs, schedules, slots, waitlist


def _flip(slot_id, patient_id, offer_id):
    """WAITING -> OFFERED for this entry. False if it is no longer WAITING."""
    try:
        config.table(waitlist.WAITLIST).update_item(
            Key={"slotId": slot_id, "patientId": patient_id},
            UpdateExpression="SET #status = :offered, offerId = :offer, offeredAt = :now",
            ConditionExpression="#status = :waiting",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":offered": waitlist.OFFERED, ":waiting": waitlist.WAITING,
                                       ":offer": offer_id, ":now": int(time.time())},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _revert(slot_id, patient_id, offer_id):
    try:
        config.table(waitlist.WAITLIST).update_item(
            Key={"slotId": slot_id, "patientId": patient_id},
            UpdateExpression="SET #status = :waiting REMOVE offerId, offeredAt",
            ConditionExpression="offerId = :offer",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":waiting": waitlist.WAITING, ":offer": offer_id},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _already_seated(slot_id, patient_id):
    seat = config.table(appointments.SEATS).get_item(
        Key={"slotId": slot_id, "patientId": patient_id}, ConsistentRead=True).get("Item")
    return seat is not None


def _offer_to_next(slot_id):
    """Give the held seat to the next patient in line. Returns the offer, or None if nobody is waiting."""
    for entry in waitlist.queue(slot_id):
        patient_id = entry["patientId"]
        if _already_seated(slot_id, patient_id):
            # They booked this slot some other way meanwhile; they no longer need the waitlist.
            config.table(waitlist.WAITLIST).delete_item(Key={"slotId": slot_id, "patientId": patient_id})
            logs.info("waitlist entry dropped: patient already has a seat", slotId=slot_id)
            continue
        offer_id = str(uuid.uuid4())
        if not _flip(slot_id, patient_id, offer_id):
            continue  # someone else took this entry first; try the next patient
        try:
            return waitlist.create_offer(slot_id, patient_id, offer_id=offer_id)
        except Exception:
            _revert(slot_id, patient_id, offer_id)
            raise
    return None


def process_slot(slot_id):
    item = config.table(appointments.SLOTS).get_item(Key=slots.slot_key(slot_id), ConsistentRead=True).get("Item")
    if not item or item.get("status") != "OPEN":
        logs.info("no offers: slot missing or not open", slotId=slot_id)
        return []
    issued = []
    for _ in range(max(1, int(item.get("capacity", 1)))):
        if waitlist.hold_seat(slot_id) is None:
            break
        try:
            offer = _offer_to_next(slot_id)
        except Exception:
            waitlist.release_hold(slot_id)
            raise
        if offer is None:
            waitlist.release_hold(slot_id)  # nobody is waiting: the seat goes back to normal booking
            break
        issued.append(offer)
        schedules.for_offer(offer["offerId"], offer["expiresAt"])
        events.publish((events.OFFER_ISSUED, {
            "offerId": offer["offerId"],
            "slotId": slot_id,
            "doctorId": item["doctorId"],
            "patientId": offer["patientId"],
            "startUtc": item["startTime"],
            "timezone": item["timezone"],
            "expiresAt": int(offer["expiresAt"]),
            "expiresAtUtc": datetime.fromtimestamp(int(offer["expiresAt"]), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "holdMinutes": config.config_int("waitlist/hold-minutes"),
        }))
        logs.metric("WaitlistPromotions")
        logs.info("hold offer issued", offerId=offer["offerId"], slotId=slot_id, expiresAt=int(offer["expiresAt"]))
    return issued


def lambda_handler(event, context):
    detail = (event or {}).get("detail") or {}
    logs.set_correlation_id(detail.get("correlationId") or getattr(context, "aws_request_id", None),
                            getattr(context, "aws_request_id", None))
    data = detail.get("data") or {}
    slot_id = data.get("slotId")
    logs.set_context(slotId=slot_id, eventId=detail.get("eventId"))
    if not slot_id:
        logs.error("SlotSeatFreed event without a slotId", event=event)
        return {"offers": 0}
    issued = process_slot(slot_id)
    logs.info("waitlist processor finished", slotId=slot_id, offersIssued=len(issued), reason=data.get("reason"))
    return {"offers": len(issued)}
