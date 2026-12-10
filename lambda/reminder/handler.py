"""Reminder Lambda (scheduled job, architecture box 7).

Emails the patient 24 h and 2 h before the appointment (CONFIG_REMINDERS_HOURS).
Two things start it:

    {"appointmentId": "<id>", "hours": 24}   the one-time schedule made when the
                                             appointment was booked or moved
    {}                                       the recurring sweeper (every 5
                                             minutes): finds reminders that are
                                             due now and were not sent

Every run checks the appointment as it is now: it must be CONFIRMED, not yet
started, and the reminder time (start - hours) must have come. So a schedule
left over from an old time (the appointment was moved) sends nothing, and a
cancelled appointment gets no reminder. The sweeper only sends a reminder that
fell due within CONFIG_REMINDERS_SWEEP_GRACE_MINUTES, for an appointment booked
before that moment (a booking made 3 h before the start gets no 24 h reminder).

Exactly once: separate dispatch-log keys protect the SNS publication and SES
email delivery for <appointmentId>#reminder-<hours>h#patient. A retry after a
partial channel failure only retries the channel that did not succeed.
"""

from datetime import UTC, datetime, timedelta

from medislot_common import appointments, config, db, dispatch, logs, schedules


def _text(row, hours):
    data = appointments.event_detail(row)
    return (f"Reminder: your {data['consultationType']} with Dr. {data['doctorName']} is in about {hours} "
            f"hours, on {data['localStart']} ({data['timezone']}).")


def _details(row, hours):
    data = appointments.event_detail(row)
    return [("Status", "Upcoming reminder"), ("Doctor", f"Dr. {data['doctorName']}"),
            ("Consultation", data["consultationType"]),
            ("Date and time", f"{data['localStart']} ({data['timezone']})"),
            ("Reminder", f"{hours} hours before the appointment"), ("Appointment ID", row["appointment_id"])]


def remind(row, hours, now, sweep=False, grace=None):
    """Send one reminder if it is due. Returns True if it was sent now."""
    start = appointments.aware(row["slot_start_utc"])
    due = start - timedelta(hours=hours)
    if row["status"] != "CONFIRMED" or start <= now:
        logs.info("reminder skipped: appointment is not upcoming", appointmentId=row["appointment_id"],
                  status=row["status"])
        return False
    if now < due:
        logs.info("reminder skipped: not due yet (the appointment moved)", appointmentId=row["appointment_id"],
                  hours=hours, due=due.isoformat())
        return False
    if sweep and (now - due > grace or appointments.aware(row["created_at"]) > due):
        return False
    return dispatch.send(
        dispatch.key(row["appointment_id"], f"reminder-{hours}h", "patient"), row["appointment_id"],
        f"Reminder{hours}h", "patient", row["patient_user_id"], f"Appointment reminder: {hours} hours to go",
        _text(row, hours), _details(row, hours))


def sweep(now):
    hours_list = schedules.reminder_hours()
    grace = timedelta(minutes=config.config_int("reminders/sweep-grace-minutes"))
    horizon = now + timedelta(hours=max(hours_list))
    with db.connection().cursor() as cur:
        cur.execute(
            """SELECT appointment_id FROM appointments
               WHERE status = 'CONFIRMED' AND slot_start_utc > %s AND slot_start_utc <= %s""",
            (appointments.naive(now), appointments.naive(horizon)))
        ids = [row["appointment_id"] for row in cur.fetchall()]
    sent = 0
    for appointment_id in ids:
        with db.connection().cursor() as cur:
            row = appointments.load(cur, appointment_id)
        for hours in hours_list:
            if row and remind(row, hours, now, sweep=True, grace=grace):
                sent += 1
    logs.info("reminder sweep finished", checked=len(ids), sent=sent)
    return {"checked": len(ids), "sent": sent}


def lambda_handler(event, context):
    event = event or {}
    run_id = getattr(context, "aws_request_id", "local")
    logs.set_correlation_id(f"reminder-{run_id}", run_id)
    now = datetime.now(UTC)
    if event.get("appointmentId"):
        hours = int(event["hours"])
        logs.set_context(appointmentId=event["appointmentId"], hours=hours)
        with db.connection().cursor() as cur:
            row = appointments.load(cur, event["appointmentId"])
        if not row:
            logs.warning("reminder for an unknown appointment")
            return {"sent": 0}
        sent = remind(row, hours, now)
        logs.info("reminder finished", sent=sent)
        return {"sent": 1 if sent else 0}
    return sweep(now)
