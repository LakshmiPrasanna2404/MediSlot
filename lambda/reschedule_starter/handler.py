"""Reschedule Starter Lambda (patient role, architecture box 5) and the steps of the reschedule saga.

    PATCH /appointments/{appointmentId}   {"slot_id": "<target slot>"}

The API call checks the rules and starts the Step Functions state machine
medislot-<env>-reschedule, which calls this same function back for each step
(the event then carries "workflowStep" instead of a route). The call waits a
few seconds (CONFIG_RESCHEDULE_WAIT_SECONDS) for the saga to end and answers
with its result; if it is still running it answers 202 and the patient sees the
result on the appointment.

Rules (each from a stack parameter, checked again by the saga's first step):
the appointment is CONFIRMED and belongs to the caller, it has been
rescheduled fewer than CONFIG_RESCHEDULE_MAX_COUNT (2) times, it
starts more than CONFIG_RESCHEDULE_CUTOFF_HOURS (6) from now, and the target is
another open slot of the same doctor and consultation type in the future (so
the fee and the doctor stay as booked: a reschedule has no refund or fee).

The saga, so the patient holds exactly one appointment at every moment:

    1. checkRules       the rules again; nothing has changed yet.
    2. claimTarget      take a seat in the target slot (the booking engine's
                        optimistic seat claim). Full: stop, nothing to undo.
    3. moveAppointment  RDS: slot, times, reschedule_count + 1.
    4. releaseOriginal  give the old seat back.
    5. finish           AppointmentRescheduled and SlotSeatFreed published,
                        reminder and no-show schedules moved to the new time.

    Compensation: if step 3 or 4 fails for good, "compensate" looks at where
    things stand. Appointment still on the old slot: release the new seat.
    Moved, old seat still held: move the appointment back and release the new
    seat. Moved and the old seat already released (the step's answer was lost):
    carry on to step 5. Either way exactly one appointment with exactly one seat.

Every step can run twice without doing anything twice.
"""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

from botocore.exceptions import ClientError

from medislot_common import appointments, config, db, events, logs, profiles, schedules, slots
from medislot_common.http import APIError, api_handler, identity, parse_body, path_param
from medislot_common.validation import uuid_value

STATE_MACHINE = "RESCHEDULE_STATE_MACHINE_ARN"
FINISHED_BADLY = ("FAILED", "TIMED_OUT", "ABORTED")

ERROR_STATUS = {
    "RescheduleNotAllowed": 409,
    "TargetSlotUnavailable": 409,
    "RescheduleCompensated": 503,
}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def rule_problem(row, now):
    """Why this appointment cannot be rescheduled now, or None."""
    if row["status"] != "CONFIRMED":
        return f"This appointment is {row['status'].replace('_', ' ').lower()} and cannot be rescheduled"
    limit = config.config_int("reschedule/max-count")
    if int(row.get("reschedule_count") or 0) >= limit:
        return f"An appointment can be rescheduled at most {limit} times"
    cutoff = config.config_int("reschedule/cutoff-hours")
    if appointments.aware(row["slot_start_utc"]) - now < timedelta(hours=cutoff):
        return f"An appointment cannot be rescheduled within {cutoff} hours of its start"
    return None


def target_problem(row, item, now):
    """Why the target slot cannot take this appointment, or None. item is the slot item (or None)."""
    if not item:
        return "The target slot was not found"
    if item.get("status") != "OPEN":
        return "The target slot is no longer open"
    if item["doctorId"] != row["doctor_id"] or int(item["consultationTypeId"]) != int(row["consultation_type_id"]):
        return "You can only move to another slot of the same doctor and consultation type"
    if item["slotId"] == row["slot_id"]:
        return "The appointment is already in that slot"
    if slots.parse_iso_utc(item["startTime"]) <= now:
        return "The target slot has already started"
    return None


# ---------------------------------------------------------------------------
# API: PATCH /appointments/{appointmentId}
# ---------------------------------------------------------------------------


def _execution_name(appointment_id, number):
    return f"{appointment_id}-{number}"


def _start_saga(payload, name):
    """Start the saga once per attempt. A run that ended badly is started again under a new name."""
    client = config.client("stepfunctions")
    arn = os.environ[STATE_MACHINE]
    body = json.dumps(payload)
    try:
        return client.start_execution(stateMachineArn=arn, name=name, input=body)["executionArn"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ExecutionAlreadyExists":
            raise
    existing = arn.replace(":stateMachine:", ":execution:") + f":{name}"
    status = client.describe_execution(executionArn=existing)["status"]
    if status not in FINISHED_BADLY:
        logs.info("reschedule saga already started", execution=name, status=status)
        return existing
    retry_name = f"{name}-{int(datetime.now(UTC).timestamp())}"
    logs.warning("reschedule saga restarted", previous=name, previousStatus=status, execution=retry_name)
    return client.start_execution(stateMachineArn=arn, name=retry_name, input=body)["executionArn"]


def _wait_for(execution_arn):
    client = config.client("stepfunctions")
    deadline = time.monotonic() + config.config_int("reschedule/wait-seconds")
    while True:
        described = client.describe_execution(executionArn=execution_arn)
        if described["status"] != "RUNNING" or time.monotonic() >= deadline:
            return described
        time.sleep(0.5)


def _failure_message(described):
    error = described.get("error")
    if error == "RescheduleNotAllowed":
        return 409, described.get("cause") or "This appointment cannot be rescheduled"
    if error == "TargetSlotUnavailable":
        return 409, (described.get("cause") or "The target slot is not available") + ". Your appointment is unchanged."
    if error == "RescheduleCompensated":
        return 503, ("The reschedule could not be completed and was undone. "
                     "Your original appointment is unchanged; please try again.")
    return 503, "The reschedule could not be completed. Please check your appointment and try again."


def reschedule(event):
    caller = identity(event, "patient")
    appointment_id = uuid_value(path_param(event, "appointmentId"), "appointmentId")
    target_id = unquote(parse_body(event)["slot_id"]).strip()
    try:
        key = slots.slot_key(target_id)
    except ValueError:
        raise APIError(400, "slot_id is not a valid slot") from None
    now = datetime.now(UTC)
    with db.connection().cursor() as cur:
        patient = profiles.require_patient(cur, caller.user_id)
        row = appointments.load(cur, appointment_id)
    if not row or row["patient_id"] != patient["patient_id"]:
        raise APIError(404, "Appointment not found")  # another patient's id looks the same as a missing one
    problem = rule_problem(row, now)
    if problem:
        raise APIError(409, problem)
    item = config.table(appointments.SLOTS).get_item(Key=key, ConsistentRead=True).get("Item")
    problem = target_problem(row, item, now)
    if problem:
        raise APIError(404 if not item else 409, problem)
    if slots.free_seats(item) <= 0:
        raise APIError(409, "The target slot is full. Your appointment is unchanged.")

    number = int(row.get("reschedule_count") or 0) + 1
    payload = {
        "appointmentId": appointment_id,
        "patientId": patient["patient_id"],
        "fromSlotId": row["slot_id"],
        "targetSlotId": target_id,
        "rescheduleNumber": number,
        "correlationId": logs.correlation_id(),
    }
    try:
        execution = _start_saga(payload, _execution_name(appointment_id, number))
    except Exception:  # noqa: BLE001 - nothing has changed; the patient can try again
        logs.metric("RescheduleStartFailures")
        logs.exception("reschedule saga could not start", appointmentId=appointment_id)
        raise APIError(503, "The reschedule could not start; your appointment is unchanged. Please try again.") from None
    logs.info("reschedule started", appointmentId=appointment_id, fromSlotId=row["slot_id"], targetSlotId=target_id,
              attempt=number, execution=execution.rsplit(":", 1)[-1])

    described = _wait_for(execution)
    if described["status"] == "RUNNING":
        return 202, {"status": "IN_PROGRESS", "appointment_id": appointment_id,
                     "message": "Your reschedule is being processed. Check your appointments in a moment."}
    if described["status"] != "SUCCEEDED":
        status, message = _failure_message(described)
        logs.warning("reschedule did not complete", appointmentId=appointment_id, outcome=described.get("error"),
                     executionStatus=described["status"])
        raise APIError(status, message)
    with db.connection().cursor() as cur:
        moved = appointments.load(cur, appointment_id)
    return 200, {"status": "RESCHEDULED", "appointment": appointments.view(moved)}


api = api_handler({"PATCH /appointments/{appointmentId}": reschedule})


# ---------------------------------------------------------------------------
# Workflow steps (called by Step Functions)
# ---------------------------------------------------------------------------


def _slot_item(slot_id):
    return config.table(appointments.SLOTS).get_item(Key=slots.slot_key(slot_id), ConsistentRead=True).get("Item")


def _seat(slot_id, patient_id):
    return config.table(appointments.SEATS).get_item(
        Key={"slotId": slot_id, "patientId": patient_id}, ConsistentRead=True).get("Item")


def _set_state(appointment_id, state):
    db.execute("UPDATE appointments SET reschedule_state = %s WHERE appointment_id = %s", (state, appointment_id))


def check_rules(event):
    now = datetime.now(UTC)
    with db.connection().cursor() as cur:
        row = appointments.load(cur, event["appointmentId"])
    if not row or row["patient_id"] != event["patientId"]:
        return {"allowed": False, "code": "RescheduleNotAllowed", "message": "Appointment not found"}
    if row["slot_id"] != event["fromSlotId"]:
        return {"allowed": False, "code": "RescheduleNotAllowed", "message": "The appointment has already moved"}
    problem = rule_problem(row, now) or target_problem(row, _slot_item(event["targetSlotId"]), now)
    if problem:
        logs.info("reschedule refused", appointmentId=event["appointmentId"], reason=problem)
        return {"allowed": False, "code": "RescheduleNotAllowed", "message": problem}
    _set_state(event["appointmentId"], "IN_PROGRESS")
    return {"allowed": True}


def claim_target(event):
    patient_id, target = event["patientId"], event["targetSlotId"]
    seat = _seat(target, patient_id)
    if seat and seat.get("appointmentId") == event["appointmentId"]:
        logs.info("target seat already claimed", slotId=target)
        return {"claimed": True}
    try:
        appointments.claim_seat(target, patient_id, event["appointmentId"])
    except APIError as exc:
        logs.info("target seat not claimed", slotId=target, status=exc.status, reason=exc.message)
        return {"claimed": False, "code": "TargetSlotUnavailable", "message": exc.message}
    return {"claimed": True}


def move_appointment(event):
    target = _slot_item(event["targetSlotId"])
    with db.transaction() as cur:
        row = appointments.load(cur, event["appointmentId"], lock=True)
        if row and row["slot_id"] == event["targetSlotId"] and row["status"] == "CONFIRMED":
            return {"moved": True, "alreadyMoved": True}
        if not row or row["status"] != "CONFIRMED" or row["slot_id"] != event["fromSlotId"]:
            raise RuntimeError("The appointment is no longer in the slot it was moved from")
        cur.execute(
            """UPDATE appointments SET slot_id = %s, slot_start_utc = %s, slot_end_utc = %s,
                      reschedule_count = reschedule_count + 1, reschedule_state = 'MOVED', version = version + 1
               WHERE appointment_id = %s AND status = 'CONFIRMED' AND slot_id = %s""",
            (event["targetSlotId"], appointments.naive(slots.parse_iso_utc(target["startTime"])),
             appointments.naive(slots.parse_iso_utc(target["endTime"])), event["appointmentId"], event["fromSlotId"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("The appointment changed while it was being moved")
    logs.info("appointment moved", appointmentId=event["appointmentId"], toSlotId=event["targetSlotId"])
    return {"moved": True}


def release_original(event):
    released = appointments.release_seat(event["fromSlotId"], event["patientId"])
    return {"released": released}


def finish(event):
    appointment_id = event["appointmentId"]
    with db.transaction() as cur:
        cur.execute("UPDATE appointments SET reschedule_state = NULL WHERE appointment_id = %s", (appointment_id,))
        row = appointments.load(cur, appointment_id)
    old = _slot_item(event["fromSlotId"]) or {}
    previous_local = None
    if old.get("startTime"):
        previous_local = slots.parse_iso_utc(old["startTime"]).astimezone(appointments.ZoneInfo(row["timezone"]))\
            .strftime("%a %d %b %Y, %H:%M")
    events.publish(
        (events.RESCHEDULED, appointments.event_detail(
            row, rescheduleCount=int(row["reschedule_count"]), previousSlotId=event["fromSlotId"],
            previousStartUtc=old.get("startTime"), previousLocalStart=previous_local)),
        (events.SEAT_FREED, {"slotId": event["fromSlotId"], "doctorId": row["doctor_id"], "seatsFreed": 1}),
    )
    schedules.replace_for_appointment(appointment_id, row["slot_start_utc"], row["slot_end_utc"])
    logs.metric("ReschedulesSucceeded")
    logs.info("appointment rescheduled", appointmentId=appointment_id, fromSlotId=event["fromSlotId"],
              toSlotId=event["targetSlotId"], rescheduleCount=int(row["reschedule_count"]))
    return {"result": "RESCHEDULED"}


def abort(event):
    """The reschedule was refused before anything moved: nothing to undo."""
    _set_state(event["appointmentId"], None)
    logs.metric("ReschedulesRefused")
    return {"result": "REFUSED"}


def compensate(event):
    """Leave the patient with exactly one appointment holding exactly one seat."""
    appointment_id, patient_id = event["appointmentId"], event["patientId"]
    from_id, target_id = event["fromSlotId"], event["targetSlotId"]
    with db.connection().cursor() as cur:
        row = appointments.load(cur, appointment_id)
    on_target = bool(row) and row["slot_id"] == target_id
    still_confirmed = bool(row) and row["status"] == "CONFIRMED"
    old_seat_held = _seat(from_id, patient_id) is not None

    if on_target and still_confirmed and not old_seat_held:
        logs.warning("reschedule completed forward: the original seat was already released",
                     appointmentId=appointment_id)
        return {"outcome": "ROLLED_FORWARD"}

    if on_target and still_confirmed:
        old = _slot_item(from_id)
        with db.transaction() as cur:
            cur.execute(
                """UPDATE appointments SET slot_id = %s, slot_start_utc = %s, slot_end_utc = %s,
                          reschedule_count = GREATEST(reschedule_count - 1, 0), reschedule_state = 'COMPENSATED',
                          version = version + 1
                   WHERE appointment_id = %s AND status = 'CONFIRMED' AND slot_id = %s""",
                (from_id, appointments.naive(slots.parse_iso_utc(old["startTime"])),
                 appointments.naive(slots.parse_iso_utc(old["endTime"])), appointment_id, target_id),
            )
    else:
        _set_state(appointment_id, "COMPENSATED")

    appointments.release_seat(target_id, patient_id)
    if not still_confirmed:
        # Cancelled meanwhile: a seat in neither slot may stay behind.
        appointments.release_seat(from_id, patient_id)
    logs.metric("ReschedulesCompensated")
    logs.warning("reschedule compensated", appointmentId=appointment_id, movedBack=on_target and still_confirmed,
                 error=event.get("error"))
    return {"outcome": "ROLLED_BACK"}


STEPS = {
    "checkRules": check_rules,
    "claimTarget": claim_target,
    "moveAppointment": move_appointment,
    "releaseOriginal": release_original,
    "finish": finish,
    "abort": abort,
    "compensate": compensate,
}


def workflow(event, context):
    logs.set_correlation_id(event.get("correlationId") or getattr(context, "aws_request_id", None),
                            getattr(context, "aws_request_id", None))
    step = event["workflowStep"]
    logs.set_context(workflowStep=step, appointmentId=event.get("appointmentId"))
    try:
        return STEPS[step](event)
    except Exception:
        logs.exception("reschedule step failed")  # Step Functions retries the step
        raise


def lambda_handler(event, context):
    if isinstance(event, dict) and "workflowStep" in event:
        return workflow(event, context)
    return api(event, context)
