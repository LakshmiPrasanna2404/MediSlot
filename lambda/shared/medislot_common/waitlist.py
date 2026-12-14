"""Waitlist queues and hold offers (DynamoDB: waitlist, hold-offers, doctor-slots, seats).

Waitlist entry   waitlist (slotId, patientId), queueOrder from a counter on
                 the slot item, so the queue is ordered by join time and
                 LSI_QueueOrder reads it in order.
                 status  WAITING -> OFFERED (a hold offer is live) -> deleted
                 (accepted, expired, or the patient left)

Hold offer       hold-offers (offerId), status PENDING -> ACCEPTED | EXPIRED |
                 DECLINED, with expiresAt (epoch seconds). While an offer is
                 PENDING it holds one seat: the slot's heldCount counts it, so
                 free seats (capacity - booked - held) never include it and
                 nobody can book it.

Exclusivity: a seat is held by raising heldCount on the slot item under the
same optimistic version check booking uses (status OPEN, version unchanged
since the free-seat count was read). Two processors racing for the last free
seat cannot both win: one of them sees a changed version, reads again, finds no
free seat and stops. So there are never more live offers than free seats, and
one freed seat is never offered to two patients. A patient whose entry is
OFFERED cannot be offered again (the flip from WAITING is conditional).

Every state change that moves a seat is one DynamoDB transaction together
with the offer's status change, so a retry or a second run (the one-time
schedule and the recurring sweeper can both fire) does it once:

    accept_offer   offer PENDING -> ACCEPTED, held -> booked, seat item, entry deleted
    close_offer    offer PENDING -> EXPIRED or DECLINED, hold released, entry deleted
"""

import secrets
import time
import uuid
from datetime import datetime

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from . import config, logs, slots
from .http import APIError

WAITLIST = "WAITLIST_TABLE"
OFFERS = "HOLD_OFFERS_TABLE"
SLOTS = "SLOTS_TABLE"
SEATS = "SEATS_TABLE"

WAITING = "WAITING"
OFFERED = "OFFERED"
PENDING = "PENDING"
ACCEPTED = "ACCEPTED"
EXPIRED = "EXPIRED"
DECLINED = "DECLINED"

QUEUE_INDEX = "LSI_QueueOrder"
PATIENT_WAITLISTS_INDEX = "GSI_Patient_Waitlists"
PATIENT_OFFERS_INDEX = "GSI_Patient_Offers"
SLOT_OFFERS_INDEX = "GSI_Slot_Offers"

CLEANUP_DAYS = 7  # offers stay readable for a week after expiry, then DynamoDB TTL removes them


def _unix_timestamp(value=None):
    """Return an epoch-seconds integer from None, a datetime, or a numeric timestamp.

    Datetimes must be timezone-aware so their epoch value is unambiguous.
    """
    if value is None:
        return int(time.time())
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        return int(value.timestamp())
    return int(value)


def hold_seconds():
    return config.config_int("waitlist/hold-minutes") * 60


def _transaction_failed(exc):
    return exc.response.get("Error", {}).get("Code") in ("TransactionCanceledException", "TransactionConflictException")


def _reasons(exc):
    return [reason.get("Code") for reason in exc.response.get("CancellationReasons", [])]


# ---------------------------------------------------------------------------
# Holding a seat for an offer
# ---------------------------------------------------------------------------


def hold_seat(slot_id):
    """Take one free seat out of circulation for an offer. Returns the slot item read, or None if no seat is free.

    Same optimistic concurrency as booking: the update only applies if the
    slot is still OPEN and its version is the one the free-seat count came from.
    """
    key = slots.slot_key(slot_id)
    table = config.table(SLOTS)
    attempts = config.config_int("booking/retry-max-attempts")
    base_ms = config.config_int("booking/retry-base-ms")
    for attempt in range(1, attempts + 1):
        item = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not item or item.get("status") != "OPEN":
            logs.info("no seat to hold: slot missing or not open", slotId=slot_id)
            return None
        if slots.free_seats(item) <= 0:
            logs.info("no seat to hold: slot has no free seat", slotId=slot_id, booked=int(item.get("bookedCount", 0)),
                      held=int(item.get("heldCount", 0)), capacity=int(item.get("capacity", 0)))
            return None
        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET heldCount = heldCount + :one, version = version + :one",
                ConditionExpression="#status = :open AND version = :version",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":one": 1, ":open": "OPEN", ":version": item["version"]},
            )
            logs.info("seat held", slotId=slot_id, attempt=attempt, heldBefore=int(item.get("heldCount", 0)))
            return item
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            logs.metric("BookingConflictRetries")
            logs.info("seat hold conflict, retrying", slotId=slot_id, attempt=attempt)
            if attempt < attempts:
                time.sleep(_jitter(base_ms, attempt))
    logs.warning("seat hold gave up after retries", slotId=slot_id, attempts=attempts)
    return None


def _jitter(base_ms, attempt):
    return secrets.SystemRandom().uniform(0, base_ms * (2 ** (attempt - 1))) / 1000


def release_hold(slot_id):
    """Put a held seat back (used when an offer could not be completed). Never lets heldCount go below zero."""
    try:
        config.table(SLOTS).update_item(
            Key=slots.slot_key(slot_id),
            UpdateExpression="SET heldCount = heldCount - :one, version = version + :one",
            ConditionExpression="heldCount > :zero",
            ExpressionAttributeValues={":one": 1, ":zero": 0},
        )
        logs.info("held seat released", slotId=slot_id)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        logs.warning("held seat was already released", slotId=slot_id)


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------


def next_queue_order(slot_id):
    """The next place in the slot's queue: an atomic counter on the slot item (the version is not touched)."""
    result = config.table(SLOTS).update_item(
        Key=slots.slot_key(slot_id),
        UpdateExpression="SET queueCounter = if_not_exists(queueCounter, :zero) + :one",
        ExpressionAttributeValues={":zero": 0, ":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(result["Attributes"]["queueCounter"])


def queue(slot_id, statuses=(WAITING,)):
    """The slot's waitlist entries in queue order (oldest first)."""
    table = config.table(WAITLIST)
    entries, start_key = [], None
    while True:
        arguments = {
            "IndexName": QUEUE_INDEX,
            "KeyConditionExpression": Key("slotId").eq(slot_id),
            "FilterExpression": Attr("status").is_in(list(statuses)),
            "ScanIndexForward": True,
            "ConsistentRead": True,
        }
        if start_key:
            arguments["ExclusiveStartKey"] = start_key
        page = table.query(**arguments)
        entries.extend(page.get("Items", []))
        start_key = page.get("LastEvaluatedKey")
        if not start_key:
            return entries


def position(slot_id, patient_id):
    """1-based place of the patient among those still waiting (None if not waiting)."""
    for number, entry in enumerate(queue(slot_id), start=1):
        if entry["patientId"] == patient_id:
            return number
    return None


def entries_of_patient(patient_id, now=None):
    """The patient's waitlist entries for slots that have not started yet."""
    now_iso = slots.iso_utc(now or slots.now_utc())
    table = config.table(WAITLIST)
    entries, start_key = [], None
    while True:
        arguments = {"IndexName": PATIENT_WAITLISTS_INDEX, "KeyConditionExpression": Key("patientId").eq(patient_id)}
        if start_key:
            arguments["ExclusiveStartKey"] = start_key
        page = table.query(**arguments)
        entries.extend(page.get("Items", []))
        start_key = page.get("LastEvaluatedKey")
        if not start_key:
            break
    return sorted((entry for entry in entries if entry.get("startTime", "") > now_iso), key=lambda e: e["startTime"])


# ---------------------------------------------------------------------------
# Offers
# ---------------------------------------------------------------------------


def create_offer(slot_id, patient_id, offer_id=None, now=None):
    """Write the PENDING offer for a seat that is already held. Returns the offer item."""
    now = _unix_timestamp(now)
    expires = now + hold_seconds()
    offer = {
        "offerId": offer_id or str(uuid.uuid4()),
        "slotId": slot_id,
        "patientId": patient_id,
        "status": PENDING,
        "createdAt": now,
        "expiresAt": expires,
        "ttl": expires + CLEANUP_DAYS * 86400,
    }
    config.table(OFFERS).put_item(Item=offer, ConditionExpression="attribute_not_exists(offerId)")
    return offer


def get_offer(offer_id):
    return config.table(OFFERS).get_item(Key={"offerId": offer_id}, ConsistentRead=True).get("Item")


def offers_of_patient(patient_id, now=None):
    """The patient's live offers (PENDING and not yet past their time), newest first."""
    now = _unix_timestamp(now)
    page = config.table(OFFERS).query(
        IndexName=PATIENT_OFFERS_INDEX,
        KeyConditionExpression=Key("patientId").eq(patient_id),
        FilterExpression=Attr("status").eq(PENDING) & Attr("expiresAt").gt(now),
        ScanIndexForward=False,
    )
    return page.get("Items", [])


def live_offers_for_slot(slot_id, now=None):
    now = _unix_timestamp(now)
    page = config.table(OFFERS).query(
        IndexName=SLOT_OFFERS_INDEX,
        KeyConditionExpression=Key("slotId").eq(slot_id),
        FilterExpression=Attr("status").eq(PENDING) & Attr("expiresAt").gt(now),
    )
    return page.get("Items", [])


def offer_view(offer):
    return {
        "offer_id": offer["offerId"],
        "slot_id": offer["slotId"],
        "status": offer["status"],
        "expires_at": int(offer["expiresAt"]),
        "seconds_left": max(0, int(offer["expiresAt"]) - int(time.time())),
    }


def close_offer(offer_id, final_status, now=None, require_past_expiry=False):
    """Expire or decline a PENDING offer and give its seat back, in one transaction.

    Returns the offer item that was closed, or None if there was nothing to
    close (already accepted, expired, declined, missing, or not yet due when
    require_past_expiry is set). Running it twice closes the offer once.
    """
    now = _unix_timestamp(now)
    offer = get_offer(offer_id)
    if not offer or offer.get("status") != PENDING:
        logs.info("offer needs no closing", offerId=offer_id, status=(offer or {}).get("status", "missing"))
        return None
    if require_past_expiry and int(offer["expiresAt"]) > now:
        logs.info("offer is not due yet", offerId=offer_id, expiresAt=int(offer["expiresAt"]), now=now)
        return None

    offer_condition = "#status = :pending"
    offer_values = {":final": final_status, ":pending": PENDING, ":now": now}
    if require_past_expiry:
        offer_condition += " AND expiresAt <= :now"
    client = config.table(OFFERS).meta.client
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": config.table(OFFERS).name,
                        "Key": {"offerId": offer_id},
                        "UpdateExpression": "SET #status = :final, closedAt = :now",
                        "ConditionExpression": offer_condition,
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": offer_values,
                    }
                },
                {
                    "Update": {
                        "TableName": config.table(SLOTS).name,
                        "Key": slots.slot_key(offer["slotId"]),
                        "UpdateExpression": "SET heldCount = heldCount - :one, version = version + :one",
                        "ConditionExpression": "heldCount > :zero",
                        "ExpressionAttributeValues": {":one": 1, ":zero": 0},
                    }
                },
            ]
        )
    except ClientError as exc:
        if not _transaction_failed(exc):
            raise
        reasons = _reasons(exc)
        if len(reasons) > 1 and reasons[0] != "ConditionalCheckFailed" and reasons[1] == "ConditionalCheckFailed":
            # The offer is still PENDING but the slot has no held seat to give back (the hold is already gone):
            # close the offer on its own so it does not stay open for ever.
            logs.warning("offer closed without a held seat to release", offerId=offer_id, slotId=offer["slotId"])
            try:
                config.table(OFFERS).update_item(
                    Key={"offerId": offer_id},
                    UpdateExpression="SET #status = :final, closedAt = :now",
                    ConditionExpression=offer_condition,
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues=offer_values,
                )
            except ClientError as inner:
                if inner.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                return None
        else:
            logs.info("offer was closed by another run", offerId=offer_id, reasons=reasons)
            return None
    _drop_entry(offer)
    logs.info("offer closed", offerId=offer_id, slotId=offer["slotId"], finalStatus=final_status)
    return offer


def _drop_entry(offer):
    """Remove the patient's waitlist entry that belongs to this offer (and no other)."""
    try:
        config.table(WAITLIST).delete_item(
            Key={"slotId": offer["slotId"], "patientId": offer["patientId"]},
            ConditionExpression="offerId = :offer",
            ExpressionAttributeValues={":offer": offer["offerId"]},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def accept_offer(offer, appointment_id, now=None):
    """Turn the hold into a booked seat for the patient, in one transaction.

    The offer must still be PENDING and inside its time; the slot must still be
    OPEN. Raises APIError(409) when the offer ran out, was already used, or the
    slot closed. A second call for the same offer fails the same way, so the
    seat is booked once.
    """
    now = _unix_timestamp(now)
    slot_id, patient_id = offer["slotId"], offer["patientId"]
    client = config.table(OFFERS).meta.client
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": config.table(OFFERS).name,
                        "Key": {"offerId": offer["offerId"]},
                        "UpdateExpression": "SET #status = :accepted, closedAt = :now",
                        "ConditionExpression": "#status = :pending AND patientId = :patient AND expiresAt > :now",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":accepted": ACCEPTED, ":pending": PENDING,
                                                      ":patient": patient_id, ":now": now},
                    }
                },
                {
                    "Update": {
                        "TableName": config.table(SLOTS).name,
                        "Key": slots.slot_key(slot_id),
                        "UpdateExpression": "SET heldCount = heldCount - :one, bookedCount = bookedCount + :one, "
                                            "version = version + :one",
                        "ConditionExpression": "#status = :open AND heldCount > :zero",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":one": 1, ":zero": 0, ":open": "OPEN"},
                    }
                },
                {
                    "Put": {
                        "TableName": config.table(SEATS).name,
                        "Item": {"slotId": slot_id, "patientId": patient_id, "appointmentId": appointment_id,
                                 "status": "BOOKED", "createdAt": now},
                        "ConditionExpression": "attribute_not_exists(patientId)",
                    }
                },
                {
                    "Delete": {
                        "TableName": config.table(WAITLIST).name,
                        "Key": {"slotId": slot_id, "patientId": patient_id},
                    }
                },
            ]
        )
    except ClientError as exc:
        if not _transaction_failed(exc):
            raise
        reasons = _reasons(exc)
        logs.info("offer could not be accepted", offerId=offer["offerId"], reasons=reasons)
        if reasons and reasons[0] == "ConditionalCheckFailed":
            raise APIError(409, "This offer has expired or was already used") from None
        if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
            raise APIError(409, "This slot is no longer open") from None
        if len(reasons) > 2 and reasons[2] == "ConditionalCheckFailed":
            raise APIError(409, "You already have a seat in this slot") from None
        raise APIError(409, "This offer could not be accepted; please try again") from None
    logs.info("offer accepted", offerId=offer["offerId"], slotId=slot_id)
