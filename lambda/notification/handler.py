"""Notification Lambda (EventBridge -> SQS -> Lambda -> SNS + SES).

The SQS event source mapping delivers every MediSlot domain event here. Supported events
produce patient/doctor notifications; each recipient is delivered to the existing
SNS topic and to the registered email address through SES. The dispatch helper
uses independent idempotency keys for SNS and email so partial failures retry
only the channel that did not succeed.

AppointmentBooked, AppointmentRescheduled, AppointmentCancelled,
WaitlistOfferIssued, WaitlistOfferExpired and DoctorBlackoutCreated are handled
here. The 24 h and 2 h reminders are handled by the Reminder job, which uses
the same SNS + SES dispatcher.
"""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from medislot_common import config, db, dispatch, logs


def _money(value):
    try:
        return f"₹{float(value):,.2f}"
    except (TypeError, ValueError):
        return ""


def _when(data):
    return f"{data.get('localStart')} ({data.get('timezone')})"


def _appointment_line(data):
    return f"{data.get('consultationType')} with Dr. {data.get('doctorName')} on {_when(data)}"


def booked(data):
    entity = data["appointmentId"]
    via = " (from the waitlist)" if data.get("viaWaitlist") else ""
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, "booked", "patient"),
         "Appointment confirmed",
         f"Your appointment is confirmed{via}: {_appointment_line(data)}. Fee {_money(data.get('fee'))}."),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, "booked", "doctor"),
         "New appointment",
         f"{data.get('patientName')} booked {data.get('consultationType')} on {_when(data)}{via}."),
    ], entity, "booked"


def rescheduled(data):
    entity = data["appointmentId"]
    number = int(data.get("rescheduleCount") or 0)
    before = f" It was on {data.get('previousLocalStart')}." if data.get("previousLocalStart") else ""
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, f"rescheduled-{number}", "patient"),
         "Appointment rescheduled",
         f"Your appointment is moved to {_when(data)} with Dr. {data.get('doctorName')}.{before}"),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, f"rescheduled-{number}", "doctor"),
         "Appointment rescheduled",
         f"{data.get('patientName')} moved their {data.get('consultationType')} to {_when(data)}.{before}"),
    ], entity, "rescheduled"


def cancelled(data):
    entity = data["appointmentId"]
    refund = f" Refund: {_money(data.get('refundAmount'))} ({data.get('refundPercent')}%)."
    messages = []
    if data.get("cancelledBy") == "doctor":
        reason = f" Reason: {data['reason']}." if data.get("reason") else ""
        messages.append(("patient", data.get("patientUserId"), dispatch.key(entity, "cancelled", "patient"),
                         "Appointment cancelled by the doctor",
                         f"Dr. {data.get('doctorName')} cancelled your {_appointment_line(data)}.{reason}{refund}"))
        messages.append(("doctor", data.get("doctorUserId"), dispatch.key(entity, "cancelled", "doctor"),
                         "Appointment cancellation recorded",
                         f"You cancelled {data.get('patientName')}'s {data.get('consultationType')} appointment "
                         f"on {_when(data)}.{refund}"))
    else:
        messages.append(("patient", data.get("patientUserId"), dispatch.key(entity, "cancelled", "patient"),
                         "Appointment cancelled",
                         f"You cancelled {_appointment_line(data)}.{refund}"))
        messages.append(("doctor", data.get("doctorUserId"), dispatch.key(entity, "cancelled", "doctor"),
                         "Appointment cancelled by the patient",
                         f"{data.get('patientName')} cancelled {data.get('consultationType')} on {_when(data)}."))
    return messages, entity, "cancelled"


def _offer_context(data):
    """Names and the doctor's local time for an offer event, which carries only ids."""
    with db.connection().cursor() as cur:
        cur.execute("SELECT user_id FROM patients WHERE patient_id = %s", (data["patientId"],))
        patient = cur.fetchone() or {}
        cur.execute(
            """SELECT d.timezone, u.first_name, u.last_name FROM doctors d
               JOIN users u ON u.user_id = d.user_id WHERE d.doctor_id = %s""", (data["doctorId"],))
        doctor = cur.fetchone() or {}
    zone = doctor.get("timezone") or data.get("timezone") or "UTC"
    start = datetime.strptime(data["startUtc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    local = start.astimezone(ZoneInfo(zone)).strftime("%a %d %b %Y, %H:%M")
    name = " ".join(part for part in (doctor.get("first_name"), doctor.get("last_name")) if part)
    return patient.get("user_id"), name, f"{local} ({zone})"


def offer_issued(data):
    user_id, doctor, when = _offer_context(data)
    minutes = data.get("holdMinutes") or config.config_int("waitlist/hold-minutes")
    return [("patient", user_id, dispatch.key(data["offerId"], "offer-issued", "patient"),
             "A seat is held for you",
             f"A seat opened with Dr. {doctor} on {when}. It is held for you for {minutes} minutes "
             f"(until {data.get('expiresAtUtc')}). Accept the offer on your waitlists page to book it.")], \
        data["offerId"], "offer-issued"


def offer_expired(data):
    user_id, doctor, when = _offer_context(data)
    return [("patient", user_id, dispatch.key(data["offerId"], "offer-expired", "patient"),
             "Your waitlist offer expired",
             f"The seat held for you with Dr. {doctor} on {when} was not accepted in time and has gone "
             f"to the next patient in line.")], data["offerId"], "offer-expired"


def blackout_created(data):
    blackout_date = data.get("blackoutDate") or "the selected date"
    reason = f" Reason: {data['reason']}." if data.get("reason") else ""
    retained = data.get("retainedAppointments") or []
    messages = []
    for appointment in retained:
        appointment_id = appointment["appointmentId"]
        messages.append((
            "patient", appointment.get("patientUserId"),
            dispatch.key(appointment_id, "blackout-kept", "patient"),
            "Your MediSlot appointment is still confirmed",
            f"Your appointment with Dr. {appointment.get('doctorName')} on "
            f"{appointment.get('localStart')} ({appointment.get('timezone')}) remains confirmed. "
            f"The doctor has marked {blackout_date} as unavailable, but your existing booking is being kept."
            f"{reason}",
        ))
    messages.append((
        "doctor", data.get("doctorUserId"),
        dispatch.key(data.get("blackoutId", blackout_date), "blackout-created", "doctor"),
        "MediSlot blackout date saved",
        f"Your blackout for {blackout_date} has been saved. "
        f"{len(retained)} existing confirmed appointment(s) were kept and their slots are closed to new bookings."
        f"{reason}",
    ))
    return messages, data.get("blackoutId", blackout_date), "blackout-created"


BUILDERS = {
    "AppointmentBooked": booked,
    "AppointmentRescheduled": rescheduled,
    "AppointmentCancelled": cancelled,
    "WaitlistOfferIssued": offer_issued,
    "WaitlistOfferExpired": offer_expired,
    "DoctorBlackoutCreated": blackout_created,
}


def _handle_event(event, context):
    detail = (event or {}).get("detail") or {}
    event_type = detail.get("eventType") or (event or {}).get("detail-type")
    logs.set_correlation_id(detail.get("correlationId") or getattr(context, "aws_request_id", None),
                            getattr(context, "aws_request_id", None))
    logs.set_context(eventType=event_type, eventId=detail.get("eventId"))
    builder = BUILDERS.get(event_type)
    if builder is None:
        logs.info("event has no notification", eventType=event_type)
        return 0
    messages, entity, label = builder(detail.get("data") or {})
    sent = 0
    for recipient, user_id, dispatch_key, subject, text in messages:
        if dispatch.send(dispatch_key, entity, event_type, recipient, user_id, subject, text):
            sent += 1
    logs.info("notifications handled", eventType=event_type, entity=entity, what=label,
              recipients=len(messages), sent=sent)
    return sent


def lambda_handler(event, context):
    """Consume EventBridge envelopes delivered through the SQS event source mapping."""
    records = (event or {}).get("Records")
    if records is None:
        # Retain direct invocation compatibility for local tests and controlled diagnostics.
        return {"sent": _handle_event(event, context)}
    total_sent = 0
    for record in records:
        body = record.get("body")
        if not body:
            raise ValueError("SQS notification record has no body")
        total_sent += _handle_event(json.loads(body), context)
    return {"sent": total_sent, "records": len(records)}
