"""No-show Lambda (scheduled job, architecture box 7).

An appointment still CONFIRMED CONFIG_NOSHOW_GRACE_MINUTES (30) after its slot
ended is marked NO_SHOW, with a refund_ledger row at 0% (nothing is refunded),
and AppointmentNoShow is published (markedBy "system"). Two things start it:

    {"appointmentId": "<id>"}   the one-time schedule made at booking time, set
                                to the slot end + 30 minutes
    {}                          the recurring sweeper (every 15 minutes):
                                every CONFIRMED appointment that is past that time

Every run looks at the appointment as it is now. It acts only on a CONFIRMED
appointment whose end + grace has passed, so a schedule left over from an old
time (the appointment was moved), a cancelled or completed appointment, or a
doctor who marked the outcome first, are all left alone. The status change is
conditional and the ledger has one row per appointment, so running it twice
marks it once.
"""

from datetime import UTC, datetime, timedelta

from medislot_common import appointments, config, db, events, logs, refunds


def mark(appointment_id, now):
    """Mark one appointment NO_SHOW if it is due. Returns True if it was marked now."""
    grace = timedelta(minutes=config.config_int("noshow/grace-minutes"))
    with db.transaction() as cur:
        row = appointments.load(cur, appointment_id, lock=True)
        if not row or row["status"] != "CONFIRMED":
            return False
        if appointments.aware(row["slot_end_utc"]) + grace > now:
            logs.info("no-show skipped: not due yet", appointmentId=appointment_id)
            return False
        cur.execute(
            """UPDATE appointments SET status = 'NO_SHOW', version = version + 1
               WHERE appointment_id = %s AND status = 'CONFIRMED'""",
            (appointment_id,))
        if cur.rowcount != 1:
            return False
        refunds.record(cur, appointment_id, row["patient_id"], refunds.for_no_show(row["consultation_fee"]))
        row = appointments.load(cur, appointment_id)
    logs.metric("OutcomesRecorded", Outcome="NO_SHOW")
    logs.info("appointment marked no-show", appointmentId=appointment_id, markedBy="system")
    events.publish((events.NO_SHOW, appointments.event_detail(row, markedBy="system")))
    return True


def sweep(now):
    cutoff = now - timedelta(minutes=config.config_int("noshow/grace-minutes"))
    with db.connection().cursor() as cur:
        cur.execute(
            """SELECT appointment_id FROM appointments
               WHERE status = 'CONFIRMED' AND slot_end_utc <= %s ORDER BY slot_end_utc""",
            (appointments.naive(cutoff),))
        ids = [row["appointment_id"] for row in cur.fetchall()]
    marked, failed = 0, []
    for appointment_id in ids:
        try:
            marked += 1 if mark(appointment_id, now) else 0
        except Exception:  # noqa: BLE001 - one bad appointment must not stop the others
            logs.exception("no-show could not be recorded", appointmentId=appointment_id)
            failed.append(appointment_id)
    logs.info("no-show sweep finished", due=len(ids), marked=marked, failed=len(failed))
    if failed:
        raise RuntimeError(f"{len(failed)} appointment(s) could not be marked")  # the scheduler's retry runs it again
    return {"due": len(ids), "marked": marked}


def lambda_handler(event, context):
    event = event or {}
    run_id = getattr(context, "aws_request_id", "local")
    logs.set_correlation_id(f"no-show-{run_id}", run_id)
    now = datetime.now(UTC)
    if event.get("appointmentId"):
        logs.set_context(appointmentId=event["appointmentId"])
        marked = mark(event["appointmentId"], now)
        logs.info("no-show job finished", marked=marked)
        return {"marked": 1 if marked else 0}
    return sweep(now)
