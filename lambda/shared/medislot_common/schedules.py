"""One-time EventBridge Scheduler schedules (architecture box 7: scheduled jobs).

Three kinds of schedule are created at run time, each one invokes a job Lambda
once and deletes itself afterwards (ActionAfterCompletion DELETE):

    reminder    24 h and 2 h before the start (CONFIG_REMINDERS_HOURS)
                medislot-<env>-reminder-<appointmentId>-<hours>h
    no-show     slot end + CONFIG_NOSHOW_GRACE_MINUTES (30)
                medislot-<env>-noshow-<appointmentId>
    offer       the moment a waitlist hold offer expires
                medislot-<env>-offer-<offerId>

The names are fixed, so a reschedule replaces the schedules of the old time
(delete, then create), and a cancellation deletes them.

A schedule is a convenience, never the only safety: the recurring sweepers in
the jobs stack run the same jobs for anything due, and each job checks the
real state (status, times, offer status) when it runs. So a schedule that is
missing, late, early or left over from an old time can never do harm, and
failing to create or delete one is logged and counted, never raised.
"""

import json
import os
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError

from . import config, logs

MINIMUM_LEAD_SECONDS = 5  # the scheduler does not accept a time in the past

REMINDER_FUNCTION = "REMINDER_FUNCTION_ARN"
NO_SHOW_FUNCTION = "NO_SHOW_FUNCTION_ARN"
OFFER_EXPIRY_FUNCTION = "OFFER_EXPIRY_FUNCTION_ARN"
SCHEDULER_ROLE = "SCHEDULER_ROLE_ARN"


def reminder_hours():
    hours = sorted({int(part) for part in config.config_value("reminders/hours").split(",")}, reverse=True)
    if not hours or hours[-1] <= 0:
        raise RuntimeError("reminders/hours needs positive whole hours, for example 24,2")
    return hours


def reminder_name(appointment_id, hours):
    return f"medislot-{config.environment()}-reminder-{appointment_id}-{hours}h"


def no_show_name(appointment_id):
    return f"medislot-{config.environment()}-noshow-{appointment_id}"


def offer_name(offer_id):
    return f"medislot-{config.environment()}-offer-{offer_id}"


def _aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _create(name, when, function_env, payload, description):
    """Create one schedule. Returns True if it exists afterwards, False if it could not be made."""
    client = config.client("scheduler")
    arguments = {
        "Name": name,
        "Description": description,
        "ScheduleExpression": f"at({when.astimezone(UTC):%Y-%m-%dT%H:%M:%S})",
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ActionAfterCompletion": "DELETE",
        "Target": {
            "Arn": os.environ[function_env],
            "RoleArn": os.environ[SCHEDULER_ROLE],
            "Input": json.dumps(payload),
            "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
        },
    }
    try:
        try:
            client.create_schedule(**arguments)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConflictException":
                raise
            # The same schedule exists (an earlier time, or a retried request): replace it.
            client.delete_schedule(Name=name)
            client.create_schedule(**arguments)
        logs.info("schedule created", schedule=name, runsAt=f"{when.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}")
        return True
    except Exception:  # noqa: BLE001 - the recurring sweeper does this job if the schedule is missing
        logs.metric("ScheduleCreateFailures")
        logs.exception("schedule could not be created", schedule=name)
        return False


def _delete(name):
    try:
        config.client("scheduler").delete_schedule(Name=name)
        logs.info("schedule deleted", schedule=name)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return  # it already ran and removed itself, or was never made
        logs.metric("ScheduleDeleteFailures")
        logs.exception("schedule could not be deleted", schedule=name)
    except Exception:  # noqa: BLE001 - a leftover schedule finds nothing to do when it runs
        logs.metric("ScheduleDeleteFailures")
        logs.exception("schedule could not be deleted", schedule=name)


def for_appointment(appointment_id, start_utc, end_utc, now=None):
    """Reminder schedules (only those still in the future) and the no-show schedule of an appointment."""
    now = now or datetime.now(UTC)
    start, end = _aware(start_utc), _aware(end_utc)
    created = []
    for hours in reminder_hours():
        when = start - timedelta(hours=hours)
        if when > now + timedelta(seconds=MINIMUM_LEAD_SECONDS):
            if _create(reminder_name(appointment_id, hours), when, REMINDER_FUNCTION,
                       {"appointmentId": appointment_id, "hours": hours},
                       f"Reminder {hours} h before appointment {appointment_id}"):
                created.append(f"reminder-{hours}h")
    when = end + timedelta(minutes=config.config_int("noshow/grace-minutes"))
    if when > now + timedelta(seconds=MINIMUM_LEAD_SECONDS):
        if _create(no_show_name(appointment_id), when, NO_SHOW_FUNCTION, {"appointmentId": appointment_id},
                   f"No-show check for appointment {appointment_id}"):
            created.append("no-show")
    return created


def delete_for_appointment(appointment_id):
    """Remove the reminder and no-show schedules of an appointment that was cancelled or moved."""
    for hours in reminder_hours():
        _delete(reminder_name(appointment_id, hours))
    _delete(no_show_name(appointment_id))


def replace_for_appointment(appointment_id, start_utc, end_utc, now=None):
    """A reschedule: the schedules of the old time go, the schedules of the new time are made."""
    delete_for_appointment(appointment_id)
    return for_appointment(appointment_id, start_utc, end_utc, now)


def for_offer(offer_id, expires_at):
    """The one-time schedule that expires a waitlist hold offer. expires_at is epoch seconds or a datetime."""
    when = expires_at if isinstance(expires_at, datetime) else datetime.fromtimestamp(int(expires_at), UTC)
    # One second after the expiry, so the job always finds the offer already past its time.
    when = max(_aware(when) + timedelta(seconds=1), datetime.now(UTC) + timedelta(seconds=MINIMUM_LEAD_SECONDS))
    return _create(offer_name(offer_id), when, OFFER_EXPIRY_FUNCTION, {"offerId": offer_id},
                   f"Expire hold offer {offer_id}")
