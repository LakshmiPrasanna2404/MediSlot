"""Notification Lambda (architecture box 8: events and notifications).

The EventBridge rule sends every MediSlot domain event here. Supported events
produce patient/doctor notifications; each recipient is delivered to the existing
SNS topic and to the registered email address through SES. The dispatch helper
uses independent idempotency keys for SNS and email so partial failures retry
only the channel that did not succeed.

AppointmentBooked, AppointmentRescheduled, AppointmentCancelled,
WaitlistOfferIssued, WaitlistOfferExpired and DoctorBlackoutCreated are handled
here. The 24 h and 2 h reminders are handled by the Reminder job, which uses
the same SNS + SES dispatcher.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from medislot_common import config, db, dispatch, logs


def _money(value):
    try:
        return f"₹{float(value):,.2f}"
    except (TypeError, ValueError):
        return ""


def _refund(data):
    if data.get("refundAmount") is None:
        return None
    percent = data.get("refundPercent")
    return f"{_money(data.get('refundAmount'))} ({percent}%)" if percent is not None else _money(data.get("refundAmount"))


def _details(*pairs):
    """(label, value) rows for the email's details table; empty values are dropped later."""
    return [(label, value) for label, value in pairs]


def _when(data):
    return f"{data.get('localStart')} ({data.get('timezone')})"


def _appointment_line(data):
    return f"{data.get('consultationType')} with Dr. {data.get('doctorName')} on {_when(data)}"


def booked(data):
    entity = data["appointmentId"]
    via = " (from the waitlist)" if data.get("viaWaitlist") else ""
    source = "Waitlist offer" if data.get("viaWaitlist") else "Direct booking"
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, "booked", "patient"),
         "Appointment confirmed",
         f"Your appointment is confirmed{via}: {_appointment_line(data)}. Fee {_money(data.get('fee'))}.",
         _details(("Status", "Confirmed"), ("Doctor", f"Dr. {data.get('doctorName')}"),
                  ("Consultation", data.get("consultationType")), ("Date and time", _when(data)),
                  ("Fee", _money(data.get("fee"))), ("Booked via", source),
                  ("Appointment ID", entity))),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, "booked", "doctor"),
         "New appointment",
         f"{data.get('patientName')} booked {data.get('consultationType')} on {_when(data)}{via}.",
         _details(("Status", "Confirmed"), ("Patient", data.get("patientName")),
                  ("Consultation", data.get("consultationType")), ("Date and time", _when(data)),
                  ("Fee", _money(data.get("fee"))), ("Booked via", source),
                  ("Appointment ID", entity))),
    ], entity, "booked"


def rescheduled(data):
    entity = data["appointmentId"]
    number = int(data.get("rescheduleCount") or 0)
    before = f" It was on {data.get('previousLocalStart')}." if data.get("previousLocalStart") else ""
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, f"rescheduled-{number}", "patient"),
         "Appointment rescheduled",
         f"Your appointment is moved to {_when(data)} with Dr. {data.get('doctorName')}.{before}",
         _details(("Status", "Rescheduled"), ("Doctor", f"Dr. {data.get('doctorName')}"),
                  ("Consultation", data.get("consultationType")), ("New date and time", _when(data)),
                  ("Previous date and time", data.get("previousLocalStart")),
                  ("Appointment ID", entity))),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, f"rescheduled-{number}", "doctor"),
         "Appointment rescheduled",
         f"{data.get('patientName')} moved their {data.get('consultationType')} to {_when(data)}.{before}",
         _details(("Status", "Rescheduled"), ("Patient", data.get("patientName")),
                  ("Consultation", data.get("consultationType")), ("New date and time", _when(data)),
                  ("Previous date and time", data.get("previousLocalStart")),
                  ("Appointment ID", entity))),
    ], entity, "rescheduled"


def cancelled(data):
    entity = data["appointmentId"]
    refund = f" Refund: {_money(data.get('refundAmount'))} ({data.get('refundPercent')}%)."
    by_doctor = data.get("cancelledBy") == "doctor"
    common = (("Status", "Cancelled"), ("Consultation", data.get("consultationType")),
              ("Date and time", _when(data)), ("Cancelled by", "Doctor" if by_doctor else "Patient"))
    messages = []
    if by_doctor:
        reason = f" Reason: {data['reason']}." if data.get("reason") else ""
        messages.append(("patient", data.get("patientUserId"), dispatch.key(entity, "cancelled", "patient"),
                         "Appointment cancelled by the doctor",
                         f"Dr. {data.get('doctorName')} cancelled your {data.get('consultationType')} appointment "
                         f"on {_when(data)}.{reason}{refund}",
                         _details(*common, ("Doctor", f"Dr. {data.get('doctorName')}"),
                                  ("Reason", data.get("reason")), ("Refund", _refund(data)),
                                  ("Appointment ID", entity))))
        messages.append(("doctor", data.get("doctorUserId"), dispatch.key(entity, "cancelled", "doctor"),
                         "Appointment cancellation recorded",
                         f"You cancelled {data.get('patientName')}'s {data.get('consultationType')} appointment "
                         f"on {_when(data)}.{refund}",
                         _details(*common, ("Patient", data.get("patientName")),
                                  ("Reason", data.get("reason")), ("Refund", _refund(data)),
                                  ("Appointment ID", entity))))
    else:
        messages.append(("patient", data.get("patientUserId"), dispatch.key(entity, "cancelled", "patient"),
                         "Appointment cancelled",
                         f"You cancelled {_appointment_line(data)}.{refund}",
                         _details(*common, ("Doctor", f"Dr. {data.get('doctorName')}"),
                                  ("Refund", _refund(data)), ("Appointment ID", entity))))
        messages.append(("doctor", data.get("doctorUserId"), dispatch.key(entity, "cancelled", "doctor"),
                         "Appointment cancelled by the patient",
                         f"{data.get('patientName')} cancelled {data.get('consultationType')} on {_when(data)}.",
                         _details(*common, ("Patient", data.get("patientName")),
                                  ("Appointment ID", entity))))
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
             f"(until {data.get('expiresAtUtc')}). Accept the offer on your waitlists page to book it.",
             _details(("Status", "Seat held for you"), ("Doctor", f"Dr. {doctor}"), ("Date and time", when),
                      ("Held for", f"{minutes} minutes"), ("Offer expires (UTC)", data.get("expiresAtUtc")),
                      ("Next step", "Accept the offer on your waitlists page")))], \
        data["offerId"], "offer-issued"


def offer_expired(data):
    user_id, doctor, when = _offer_context(data)
    return [("patient", user_id, dispatch.key(data["offerId"], "offer-expired", "patient"),
             "Your waitlist offer expired",
             f"The seat held for you with Dr. {doctor} on {when} was not accepted in time and has gone "
             f"to the next patient in line.",
             _details(("Status", "Offer expired"), ("Doctor", f"Dr. {doctor}"), ("Date and time", when),
                      ("What happens now", "The seat went to the next patient in line")))], \
        data["offerId"], "offer-expired"


def blackout_created(data):
    blackout_date = data.get("blackoutDate") or "the selected date"
    reason = f" Reason: {data['reason']}." if data.get("reason") else ""
    retained = data.get("retainedAppointments") or []
    messages = []
    for appointment in retained:
        appointment_id = appointment["appointmentId"]
        when = f"{appointment.get('localStart')} ({appointment.get('timezone')})"
        messages.append((
            "patient", appointment.get("patientUserId"),
            dispatch.key(appointment_id, "blackout-kept", "patient"),
            "Your MediSlot appointment is still confirmed",
            f"Your appointment with Dr. {appointment.get('doctorName')} on "
            f"{appointment.get('localStart')} ({appointment.get('timezone')}) remains confirmed. "
            f"The doctor has marked {blackout_date} as unavailable, but your existing booking is being kept."
            f"{reason}",
            _details(("Status", "Still confirmed"), ("Doctor", f"Dr. {appointment.get('doctorName')}"),
                     ("Date and time", when), ("Doctor unavailable on", blackout_date),
                     ("Reason", data.get("reason")), ("Appointment ID", appointment_id)),
        ))
    messages.append((
        "doctor", data.get("doctorUserId"),
        dispatch.key(data.get("blackoutId", blackout_date), "blackout-created", "doctor"),
        "MediSlot blackout date saved",
        f"Your blackout for {blackout_date} has been saved. "
        f"{len(retained)} existing confirmed appointment(s) were kept and their slots are closed to new bookings."
        f"{reason}",
        _details(("Status", "Blackout saved"), ("Blackout date", blackout_date),
                 ("Reason", data.get("reason")), ("Confirmed appointments kept", len(retained))),
    ))
    return messages, data.get("blackoutId", blackout_date), "blackout-created"


def completed(data):
    """Notify both sides when the doctor records a consultation as completed."""
    entity = data["appointmentId"]
    marked_by = data.get("markedBy") or "doctor"
    if marked_by == "doctor":
        patient_text = (
            f"Your appointment {_appointment_line(data)} has been marked as completed by the doctor."
        )
        doctor_text = (
            f"You marked {data.get('patientName')}'s {data.get('consultationType')} appointment "
            f"on {_when(data)} as completed."
        )
    else:
        patient_text = f"Your appointment {_appointment_line(data)} has been marked as completed."
        doctor_text = (
            f"{data.get('patientName')}'s {data.get('consultationType')} appointment "
            f"on {_when(data)} has been marked as completed."
        )
    common = (("Status", "Completed"), ("Consultation", data.get("consultationType")),
              ("Date and time", _when(data)), ("Marked by", marked_by.capitalize()),
              ("Appointment ID", entity))
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, "completed", "patient"),
         "Appointment completed", patient_text,
         _details(common[0], ("Doctor", f"Dr. {data.get('doctorName')}"), *common[1:])),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, "completed", "doctor"),
         "Appointment marked completed", doctor_text,
         _details(common[0], ("Patient", data.get("patientName")), *common[1:])),
    ], entity, "completed"


def no_show(data):
    """Notify both sides when an appointment becomes NO_SHOW (system or doctor)."""
    entity = data["appointmentId"]
    marked_by = data.get("markedBy") or "system"
    if marked_by == "system":
        patient_text = (
            f"Your appointment {_appointment_line(data)} was automatically marked as NO-SHOW "
            "because no outcome was recorded within 30 minutes after the scheduled end time. "
            "No refund applies."
        )
        doctor_text = (
            f"{data.get('patientName')}'s {data.get('consultationType')} appointment on {_when(data)} "
            "was automatically marked as NO-SHOW because no outcome was recorded within 30 minutes "
            "after the scheduled end time. No refund applies."
        )
    else:
        patient_text = (
            f"Your appointment {_appointment_line(data)} was marked as NO-SHOW by the doctor. "
            "No refund applies."
        )
        doctor_text = (
            f"You marked {data.get('patientName')}'s {data.get('consultationType')} appointment "
            f"on {_when(data)} as NO-SHOW. No refund applies."
        )
    common = (("Status", "No-show"), ("Consultation", data.get("consultationType")),
              ("Date and time", _when(data)),
              ("Marked by", "System (30 minutes after the end time)" if marked_by == "system" else "Doctor"),
              ("Refund", "Not applicable"), ("Appointment ID", entity))
    return [
        ("patient", data.get("patientUserId"), dispatch.key(entity, "no-show", "patient"),
         "Appointment marked as no-show", patient_text,
         _details(common[0], ("Doctor", f"Dr. {data.get('doctorName')}"), *common[1:])),
        ("doctor", data.get("doctorUserId"), dispatch.key(entity, "no-show", "doctor"),
         "Appointment marked as no-show", doctor_text,
         _details(common[0], ("Patient", data.get("patientName")), *common[1:])),
    ], entity, "no-show"


BUILDERS = {
    "AppointmentBooked": booked,
    "AppointmentRescheduled": rescheduled,
    "AppointmentCancelled": cancelled,
    "AppointmentCompleted": completed,
    "AppointmentNoShow": no_show,
    "WaitlistOfferIssued": offer_issued,
    "WaitlistOfferExpired": offer_expired,
    "DoctorBlackoutCreated": blackout_created,
}


def lambda_handler(event, context):
    detail = (event or {}).get("detail") or {}
    event_type = detail.get("eventType") or (event or {}).get("detail-type")
    logs.set_correlation_id(detail.get("correlationId") or getattr(context, "aws_request_id", None),
                            getattr(context, "aws_request_id", None))
    logs.set_context(eventType=event_type, eventId=detail.get("eventId"))
    builder = BUILDERS.get(event_type)
    if builder is None:
        logs.info("event has no notification", eventType=event_type)
        return {"sent": 0}
    messages, entity, label = builder(detail.get("data") or {})
    sent = 0
    for recipient, user_id, dispatch_key, subject, text, details in messages:
        if dispatch.send(dispatch_key, entity, event_type, recipient, user_id, subject, text, details):
            sent += 1
    logs.info("notifications handled", eventType=event_type, entity=entity, what=label, recipients=len(messages), sent=sent)
    return {"sent": sent}
