"""Waitlist Lambda (patient role, architecture box 5).

    POST   /slots/{slotId}/waitlist           join the waitlist of a full slot
    DELETE /slots/{slotId}/waitlist           leave it (or turn down a live offer)
    GET    /patients/me/waitlists             the caller's waitlists and pending offers
    POST   /waitlist-offers/{offerId}/accept  take the seat held for the caller

Join: the slot must exist, be OPEN, in the future and have no free seat (a
seat held for an offer is not free). The caller must not already hold an
appointment in it, may be on each waitlist once and on at most
CONFIG_WAITLIST_MAX_PER_PATIENT (5) waitlists for upcoming slots. The place in
the queue is an atomic counter on the slot item, so the queue is in join order.
The patient's row is locked while the limit is counted, so two joins at once
cannot pass the cap together.

Accept: one DynamoDB transaction turns the held seat into a booked seat (the
offer must be PENDING, the caller's, and inside its time), then the appointment
row is written to RDS like a booking. The offer id is the idempotency key
(offer-<offerId>), so pressing the button twice returns the same appointment.
The 3-upcoming-per-doctor limit applies here too.
"""

import uuid
from datetime import UTC, datetime
from urllib.parse import unquote

import pymysql
from botocore.exceptions import ClientError

from medislot_common import appointments, config, db, events, logs, profiles, schedules, slots, waitlist
from medislot_common.http import APIError, api_handler, identity, path_param
from medislot_common.validation import uuid_value


def _slot_from_path(event):
    slot_id = unquote(path_param(event, "slotId")).strip()
    try:
        key = slots.slot_key(slot_id)
    except ValueError:
        raise APIError(400, "slotId is not a valid slot") from None
    return slot_id, key


# ---------------------------------------------------------------------------
# POST /slots/{slotId}/waitlist
# ---------------------------------------------------------------------------


def join(event):
    caller = identity(event, "patient")
    slot_id, key = _slot_from_path(event)
    now = datetime.now(UTC)
    item = config.table(appointments.SLOTS).get_item(Key=key, ConsistentRead=True).get("Item")
    if not item:
        raise APIError(404, "Slot not found")
    if item.get("status") != "OPEN":
        raise APIError(409, "This slot is no longer open")
    if slots.parse_iso_utc(item["startTime"]) <= now:
        raise APIError(409, "This slot has already started")
    if slots.free_seats(item) > 0:
        raise APIError(409, "This slot still has a free seat; book it instead of joining the waitlist")
    limit = config.config_int("waitlist/max-per-patient")

    with db.transaction() as cur:
        # One join at a time per patient, so the cap below is exact.
        patient = profiles.require_patient(cur, caller.user_id)
        cur.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE", (patient["patient_id"],))
        cur.execute("SELECT 1 AS held FROM appointments WHERE patient_id = %s AND slot_id = %s AND status = 'CONFIRMED'",
                    (patient["patient_id"], slot_id))
        if cur.fetchone():
            raise APIError(409, "You already have an appointment in this slot")
        existing = waitlist.entries_of_patient(patient["patient_id"], now)
        if any(entry["slotId"] == slot_id for entry in existing):
            raise APIError(409, "You are already on the waitlist for this slot")
        if len(existing) >= limit:
            raise APIError(409, f"You can be on at most {limit} waitlists at once")
        order = waitlist.next_queue_order(slot_id)
        entry = {
            "slotId": slot_id,
            "patientId": patient["patient_id"],
            "queueOrder": order,
            "status": waitlist.WAITING,
            "createdAt": int(now.timestamp() * 1000),
            "startTime": item["startTime"],
            "endTime": item["endTime"],
            "doctorId": item["doctorId"],
            "consultationTypeId": int(item["consultationTypeId"]),
            "timezone": item["timezone"],
        }
        try:
            config.table(waitlist.WAITLIST).put_item(Item=entry, ConditionExpression="attribute_not_exists(patientId)")
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise APIError(409, "You are already on the waitlist for this slot") from None
            raise

    # A seat may have been freed while the entry was being written: ask the processor to look again.
    latest = config.table(appointments.SLOTS).get_item(Key=key, ConsistentRead=True).get("Item") or item
    if slots.free_seats(latest) > 0:
        events.publish((events.SEAT_FREED, {"slotId": slot_id, "doctorId": item["doctorId"], "seatsFreed": 0,
                                            "reason": "waitlist-join-recheck"}))
    place = waitlist.position(slot_id, patient["patient_id"])
    logs.metric("WaitlistJoins")
    logs.info("waitlist joined", slotId=slot_id, queueOrder=order, position=place)
    return 201, {"waitlist": {"slot_id": slot_id, "position": place, "status": waitlist.WAITING}}


# ---------------------------------------------------------------------------
# DELETE /slots/{slotId}/waitlist
# ---------------------------------------------------------------------------


def leave(event):
    caller = identity(event, "patient")
    slot_id, _ = _slot_from_path(event)
    with db.connection().cursor() as cur:
        patient = profiles.require_patient(cur, caller.user_id)
    table = config.table(waitlist.WAITLIST)
    entry = table.get_item(Key={"slotId": slot_id, "patientId": patient["patient_id"]}, ConsistentRead=True).get("Item")
    if not entry:
        raise APIError(404, "You are not on the waitlist for this slot")
    if entry.get("status") == waitlist.OFFERED and entry.get("offerId"):
        # Turning down a live offer: the seat goes back and on to the next patient in line.
        closed = waitlist.close_offer(entry["offerId"], waitlist.DECLINED)
        if closed:
            events.publish((events.SEAT_FREED, {"slotId": slot_id, "doctorId": closed["slotId"].partition("#")[0],
                                                "seatsFreed": 1, "reason": "offer-declined"}))
    try:
        table.delete_item(Key={"slotId": slot_id, "patientId": patient["patient_id"]})
    except ClientError:
        logs.exception("waitlist entry could not be removed", slotId=slot_id)
        raise
    logs.metric("WaitlistLeaves")
    logs.info("waitlist left", slotId=slot_id, hadOffer=entry.get("status") == waitlist.OFFERED)
    return 204, None


# ---------------------------------------------------------------------------
# GET /patients/me/waitlists
# ---------------------------------------------------------------------------


def _doctor_details(doctor_ids, type_ids):
    doctors, types = {}, {}
    with db.connection().cursor() as cur:
        if doctor_ids:
            marks = ", ".join(["%s"] * len(doctor_ids))
            cur.execute(
                f"""SELECT d.doctor_id, u.first_name, u.last_name, h.name AS hospital_name, h.city
                    FROM doctors d JOIN users u ON u.user_id = d.user_id
                    LEFT JOIN hospitals h ON h.hospital_id = d.hospital_id
                    WHERE d.doctor_id IN ({marks})""", list(doctor_ids))
            doctors = {row["doctor_id"]: row for row in cur.fetchall()}
        if type_ids:
            marks = ", ".join(["%s"] * len(type_ids))
            cur.execute(f"SELECT consultation_type_id, name FROM consultation_types WHERE consultation_type_id IN ({marks})",
                        list(type_ids))
            types = {row["consultation_type_id"]: row["name"] for row in cur.fetchall()}
    return doctors, types


def list_waitlists(event):
    caller = identity(event, "patient")
    now = datetime.now(UTC)
    with db.connection().cursor() as cur:
        patient = profiles.require_patient(cur, caller.user_id)
    entries = waitlist.entries_of_patient(patient["patient_id"], now)
    offers = {offer["slotId"]: offer for offer in waitlist.offers_of_patient(patient["patient_id"])}
    doctors, types = _doctor_details({e["doctorId"] for e in entries}, {int(e["consultationTypeId"]) for e in entries})
    result = []
    for entry in entries:
        zone_start = slots.parse_iso_utc(entry["startTime"])
        doctor = doctors.get(entry["doctorId"]) or {}
        offer = offers.get(entry["slotId"]) if entry.get("status") == waitlist.OFFERED else None
        result.append({
            "slot_id": entry["slotId"],
            "status": entry["status"],
            "position": (waitlist.position(entry["slotId"], patient["patient_id"])
                         if entry["status"] == waitlist.WAITING else None),
            "start_utc": entry["startTime"],
            "local_start": zone_start.astimezone(appointments.ZoneInfo(entry["timezone"])).isoformat(),
            "timezone": entry["timezone"],
            "consultation_type_name": types.get(int(entry["consultationTypeId"])),
            "doctor": {"doctor_id": entry["doctorId"], "first_name": doctor.get("first_name"),
                       "last_name": doctor.get("last_name"), "hospital_name": doctor.get("hospital_name"),
                       "city": doctor.get("city")},
            "offer": waitlist.offer_view(offer) if offer else None,
        })
    logs.info("waitlists listed", count=len(result), pendingOffers=sum(1 for r in result if r["offer"]))
    return 200, {"waitlists": result, "max_waitlists": config.config_int("waitlist/max-per-patient")}


# ---------------------------------------------------------------------------
# POST /waitlist-offers/{offerId}/accept
# ---------------------------------------------------------------------------


def _existing_booking(patient_id, key):
    with db.connection().cursor() as cur:
        cur.execute(appointments.VIEW_SQL + " WHERE a.patient_id = %s AND a.idempotency_key = %s", (patient_id, key))
        return cur.fetchone()


def accept(event):
    caller = identity(event, "patient")
    offer_id = uuid_value(path_param(event, "offerId"), "offerId")
    now = datetime.now(UTC)
    with db.connection().cursor() as cur:
        patient = profiles.require_patient(cur, caller.user_id)
    profiles.require_complete_patient_profile(patient)
    offer = waitlist.get_offer(offer_id)
    if not offer or offer["patientId"] != patient["patient_id"]:
        raise APIError(404, "Offer not found")  # another patient's offer looks the same as a missing one
    key = f"offer-{offer_id}"
    earlier = _existing_booking(patient["patient_id"], key)
    if earlier:
        return 200, {"appointment": appointments.view(earlier)}  # the same offer accepted twice
    if offer["status"] != waitlist.PENDING or int(offer["expiresAt"]) <= int(now.timestamp()):
        raise APIError(409, "This offer has expired or was already used")

    slot_id = offer["slotId"]
    item = config.table(appointments.SLOTS).get_item(Key=slots.slot_key(slot_id), ConsistentRead=True).get("Item")
    if not item or item.get("status") != "OPEN":
        raise APIError(409, "This slot is no longer open")
    start, end = slots.parse_iso_utc(item["startTime"]), slots.parse_iso_utc(item["endTime"])
    if start <= now:
        raise APIError(409, "This slot has already started")
    doctor_id, type_id = item["doctorId"], int(item["consultationTypeId"])
    limit = config.config_int("booking/max-upcoming-per-doctor")
    appointment_id = str(uuid.uuid4())

    accepted = False
    try:
        with db.transaction() as cur:
            cur.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE", (patient["patient_id"],))
            cur.execute(
                """SELECT COUNT(*) AS n FROM appointments
                   WHERE patient_id = %s AND doctor_id = %s AND status = 'CONFIRMED' AND slot_start_utc > %s""",
                (patient["patient_id"], doctor_id, appointments.naive(now)))
            if int(cur.fetchone()["n"]) >= limit:
                raise APIError(409, f"You can have at most {limit} upcoming appointments with the same doctor")
            cur.execute("SELECT fee, is_active FROM doctor_consultation_types WHERE doctor_id = %s AND consultation_type_id = %s",
                        (doctor_id, type_id))
            offered = cur.fetchone()
            if not offered or not offered["is_active"]:
                raise APIError(409, "The doctor no longer offers this consultation type")

            waitlist.accept_offer(offer, appointment_id, now)
            accepted = True
            cur.execute(
                """INSERT INTO appointments (appointment_id, patient_id, doctor_id, slot_id, consultation_type_id,
                                             slot_start_utc, slot_end_utc, consultation_fee, status, idempotency_key)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'CONFIRMED', %s)""",
                (appointment_id, patient["patient_id"], doctor_id, slot_id, type_id, appointments.naive(start),
                 appointments.naive(end), offered["fee"], key))
            row = appointments.load(cur, appointment_id)
    except pymysql.err.IntegrityError as exc:
        if accepted:
            _give_back(slot_id, patient["patient_id"], doctor_id)
        if "uq_patient_idempotency" in str(exc):
            earlier = _existing_booking(patient["patient_id"], key)
            if earlier:
                return 200, {"appointment": appointments.view(earlier)}
        raise
    except BaseException:
        if accepted:
            _give_back(slot_id, patient["patient_id"], doctor_id)
        raise

    logs.metric("WaitlistAccepted")
    logs.metric("AppointmentsBooked")
    logs.info("hold offer accepted", offerId=offer_id, appointmentId=appointment_id, slotId=slot_id)
    events.publish((events.BOOKED, appointments.event_detail(row, viaWaitlist=True, offerId=offer_id)))
    schedules.for_appointment(appointment_id, row["slot_start_utc"], row["slot_end_utc"])
    return 201, {"appointment": appointments.view(row)}


def _give_back(slot_id, patient_id, doctor_id):
    """The seat was booked but the appointment row could not be written: free the seat for the next patient."""
    try:
        appointments.release_seat(slot_id, patient_id)
        events.publish((events.SEAT_FREED, {"slotId": slot_id, "doctorId": doctor_id, "seatsFreed": 1,
                                            "reason": "offer-accept-failed"}))
    except Exception:  # noqa: BLE001 - logged; the seat count is then one too high until fixed by hand
        logs.metric("SeatReleaseFailures")
        logs.exception("seat could not be given back after a failed offer acceptance", slotId=slot_id)


lambda_handler = api_handler(
    {
        "POST /slots/{slotId}/waitlist": join,
        "DELETE /slots/{slotId}/waitlist": leave,
        "GET /patients/me/waitlists": list_waitlists,
        "POST /waitlist-offers/{offerId}/accept": accept,
    }
)
