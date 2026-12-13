"""Notification dispatch and blackout event construction."""

from availability import handler as availability_handler
from notification import handler as notification_handler

from medislot_common import config, db, dispatch, events, slots


class _Table:
    def __init__(self):
        self.records = {}

    def update_item(self, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        from botocore.exceptions import ClientError
        key = Key["dispatchKey"]
        values = ExpressionAttributeValues or {}
        record = self.records.get(key)
        reclaimable = record and (
            record.get("status") == values.get(":failed")
            or (record.get("status") == values.get(":in_progress")
                and record.get("lastAttemptAt", 0) < values.get(":stale", 0))
        )
        if ConditionExpression and record and not reclaimable:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "already claimed"}},
                "UpdateItem",
            )
        if "ADD attemptCount" in UpdateExpression:
            record = record or {"retryCount": 0, "attemptCount": 0}
            record.update({
                "entityId": values[":entity"], "eventType": values[":event"],
                "recipient": values[":recipient"], "status": values[":in_progress"],
                "lastAttemptAt": values[":now"],
            })
            record["attemptCount"] += 1
        elif "ADD retryCount" in UpdateExpression:
            record = record or {"retryCount": 0, "attemptCount": 0}
            record.update({"status": values[":failed"], "lastError": values[":error"]})
            record["retryCount"] += 1
        elif "REMOVE lastError" in UpdateExpression:
            record.update({"status": values[":sent"], "sentAt": values[":now"]})
            record.pop("lastError", None)
        self.records[key] = record


class _Client:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def create_topic(self, **kwargs):
        self.topic_args = kwargs
        name = kwargs["Name"]
        return {"TopicArn": f"arn:aws:sns:us-east-1:123456789012:{name}"}

    def list_subscriptions_by_topic(self, **kwargs):
        return {"Subscriptions": []}

    def subscribe(self, **kwargs):
        self.subscription = kwargs
        return {"SubscriptionArn": "pending confirmation"}

    def unsubscribe(self, **kwargs):
        self.unsubscribed = kwargs

    def publish(self, **kwargs):
        if self.fail:
            raise RuntimeError("sns down")
        self.calls.append(kwargs)


def _setup(monkeypatch, sns=None):
    table = _Table()
    sns = sns or _Client()
    monkeypatch.setattr(config, "table", lambda _name: table)
    monkeypatch.setattr(config, "client", lambda _service: sns)
    monkeypatch.setattr(config, "environment", lambda: "dev")
    monkeypatch.setattr(
        db,
        "fetch_one",
        lambda _sql, params: {
            "email": f"{params[0]}@example.com",
        },
    )
    return table, sns


_KEY = "appointment-9#booked#patient"
_ARGS = (_KEY, "appointment-9", "AppointmentBooked", "patient",
         "user-1", "Appointment confirmed", "Your appointment is confirmed.")


def test_dispatch_publishes_once_and_records_attempts(monkeypatch):
    table, sns = _setup(monkeypatch)
    assert dispatch.send(*_ARGS) is True
    assert dispatch.send(*_ARGS) is False
    assert len(sns.calls) == 1
    assert sns.calls[0]["TopicArn"].endswith("medislot-dev-user-user-1")
    assert sns.calls[0]["Subject"] == "Appointment confirmed"
    assert sns.subscription["Endpoint"] == "user-1@example.com"
    assert sns.calls[0]["MessageAttributes"]["recipientUserId"]["StringValue"] == "user-1"
    record = table.records[_KEY]
    assert (record["status"], record["attemptCount"], record["retryCount"]) == ("SENT", 1, 0)
    assert list(table.records) == [_KEY]  # one item per notification


def test_each_user_gets_a_distinct_topic_and_email_subscription(monkeypatch):
    _table, sns = _setup(monkeypatch)

    patient_topic = dispatch.ensure_user_topic("patient-user-A")
    doctor_topic = dispatch.ensure_user_topic("doctor-user-B")

    assert patient_topic != doctor_topic
    assert "medislot-dev-user-patient-user-A" in patient_topic
    assert "medislot-dev-user-doctor-user-B" in doctor_topic
    assert sns.subscription["Endpoint"] == "doctor-user-b@example.com"
    assert sns.subscription["TopicArn"] == doctor_topic


def test_missing_user_email_prevents_topic_creation_or_publish(monkeypatch):
    import pytest

    _table, sns = _setup(monkeypatch)
    monkeypatch.setattr(db, "fetch_one", lambda *_args: None)

    with pytest.raises(ValueError, match="No active email address"):
        dispatch.send(*_ARGS)

    assert not hasattr(sns, "topic_args")
    assert sns.calls == []


def test_retry_count_increases_on_each_failure_and_stays_after_success(monkeypatch):
    import pytest

    table, _sns = _setup(monkeypatch, sns=_Client(fail=True))
    for expected in (1, 2):
        with pytest.raises(RuntimeError):
            dispatch.send(*_ARGS)
        assert table.records[_KEY]["status"] == "FAILED"
        assert table.records[_KEY]["retryCount"] == expected
        assert table.records[_KEY]["attemptCount"] == expected

    healthy = _Client()
    monkeypatch.setattr(config, "client", lambda _service: healthy)
    assert dispatch.send(*_ARGS) is True
    assert table.records[_KEY]["status"] == "SENT"
    assert table.records[_KEY]["attemptCount"] == 3
    assert table.records[_KEY]["retryCount"] == 2
    assert "lastError" not in table.records[_KEY]


def test_abandoned_in_progress_attempt_is_reclaimed_after_the_stale_window(monkeypatch):
    table, sns = _setup(monkeypatch)
    table.records[_KEY] = {"status": "IN_PROGRESS", "retryCount": 0, "attemptCount": 1, "lastAttemptAt": 1}
    assert dispatch.send(*_ARGS) is True
    assert table.records[_KEY]["status"] == "SENT"
    assert table.records[_KEY]["attemptCount"] == 2
    assert len(sns.calls) == 1


def test_recent_in_progress_attempt_is_not_duplicated(monkeypatch):
    import time
    table, sns = _setup(monkeypatch)
    table.records[_KEY] = {"status": "IN_PROGRESS", "retryCount": 0, "attemptCount": 1,
                           "lastAttemptAt": int(time.time())}
    assert dispatch.send(*_ARGS) is False
    assert sns.calls == []


def test_message_is_structured_text_with_a_details_block(monkeypatch):
    _table, sns = _setup(monkeypatch)
    details = [("Doctor", "Dr. Rao"), ("Date and time", "Sat 05 Dec 2026, 10:00 (Asia/Kolkata)"),
               ("Reason", ""), ("Fee", None)]
    dispatch.send(*_ARGS, details)
    text = sns.calls[0]["Message"]
    assert text.startswith("Appointment confirmed\n\nYour appointment is confirmed.")
    assert "Details\n-------" in text
    assert "Doctor        : Dr. Rao" in text
    assert "Date and time : Sat 05 Dec 2026, 10:00 (Asia/Kolkata)" in text
    assert "Reason" not in text and "Fee" not in text  # empty rows are dropped
    assert "automated message" in text


def test_message_without_details_has_no_details_block():
    text = dispatch.format_message("Hello", "Body text")
    assert "Body text" in text and "Details" not in text


def test_unknown_recipient_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        dispatch.send("k", "e", "E", "admin", "u", "s", "m")


def test_blackout_event_notifies_retained_patient_and_doctor():
    messages, entity, label = notification_handler.blackout_created({
        "blackoutId": "blackout-10",
        "blackoutDate": "2026-12-05",
        "reason": "Conference",
        "doctorUserId": "doctor-user-1",
        "retainedAppointments": [{
            "appointmentId": "appointment-1",
            "patientUserId": "patient-user-1",
            "doctorName": "Example Doctor",
            "localStart": "Sat 05 Dec 2026, 10:00",
            "timezone": "Asia/Kolkata",
        }],
    })
    assert entity == "blackout-10"
    assert label == "blackout-created"
    assert [message[0] for message in messages] == ["patient", "doctor"]
    assert "remains confirmed" in messages[0][4]
    assert "1 existing confirmed appointment" in messages[1][4]



def test_booking_cancellation_and_reschedule_builders_have_both_recipients():
    common = {
        "appointmentId": "appointment-2",
        "patientUserId": "patient-user-2",
        "doctorUserId": "doctor-user-2",
        "doctorName": "Example Doctor",
        "patientName": "Example Patient",
        "consultationType": "General Consultation",
        "localStart": "Sat 05 Dec 2026, 10:00",
        "timezone": "Asia/Kolkata",
        "fee": "500.00",
        "refundAmount": "500.00",
        "refundPercent": 100,
        "cancelledBy": "doctor",
    }
    for event_type in ("AppointmentBooked", "AppointmentRescheduled", "AppointmentCancelled"):
        builder = notification_handler.BUILDERS[event_type]
        data = {**common, "rescheduleCount": 1}
        messages, _entity, _label = builder(data)
        assert messages
        assert all(item[1] for item in messages)
        assert {item[0] for item in messages} <= {"patient", "doctor"}



def test_create_blackout_publishes_retained_appointments(monkeypatch):
    from contextlib import contextmanager
    from datetime import UTC, date, datetime

    published = []
    doctor = {
        "doctor_id": "doctor-1", "user_id": "doctor-user-1", "first_name": "Asha",
        "last_name": "Rao", "timezone": "Asia/Kolkata", "is_active": 1,
    }
    retained_row = {
        "appointment_id": "appointment-1",
        "slot_start_utc": datetime(2026, 12, 5, 4, 30),
        "slot_end_utc": datetime(2026, 12, 5, 5, 0),
        "consultation_type_name": "General Consultation",
        "patient_user_id": "patient-user-1",
        "patient_first_name": "Ravi",
        "patient_last_name": "Kumar",
    }

    class Cursor:
        lastrowid = 42

        def execute(self, *_args):
            return None

        def fetchall(self):
            return [retained_row]

    @contextmanager
    def transaction():
        yield Cursor()

    monkeypatch.setattr(availability_handler, "_doctor", lambda _cur, _event: doctor)
    monkeypatch.setattr(db, "transaction", transaction)
    monkeypatch.setattr(slots, "local_today", lambda *_args: date(2026, 12, 1))
    monkeypatch.setattr(slots, "now_utc", lambda: datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(slots, "doctor_local_range", lambda *_args: (
        datetime(2026, 12, 4, 18, 30, tzinfo=UTC), datetime(2026, 12, 5, 18, 30, tzinfo=UTC)
    ))
    monkeypatch.setattr(availability_handler, "_sync", lambda _doctor_id: {"updated": 1})
    monkeypatch.setattr(events, "publish", lambda *items: published.extend(items) or items)

    status, response = availability_handler.create_blackout({
        "body": '{"date":"2026-12-05","reason":"Conference"}',
        "requestContext": {"authorizer": {"lambda": {"userId": "doctor-user-1"}}},
    })

    assert status == 201
    assert response["retained_appointments"] == 1
    assert len(published) == 1
    event_type, data = published[0]
    assert event_type == events.BLACKOUT_CREATED
    assert data["retainedAppointments"][0]["appointmentId"] == "appointment-1"
    assert data["retainedAppointments"][0]["patientUserId"] == "patient-user-1"
    assert data["retainedAppointments"][0]["localStart"] == "Sat 05 Dec 2026, 10:00"



def test_completed_event_builds_patient_and_doctor_notifications():
    data = {
        "appointmentId": "appointment-completed-1",
        "patientUserId": "patient-user-1",
        "doctorUserId": "doctor-user-1",
        "doctorName": "Example Doctor",
        "patientName": "Example Patient",
        "consultationType": "General Consultation",
        "localStart": "Fri 04 Dec 2026, 10:00",
        "timezone": "Asia/Kolkata",
        "markedBy": "doctor",
    }
    messages, entity, label = notification_handler.completed(data)
    assert entity == "appointment-completed-1"
    assert label == "completed"
    assert [message[0] for message in messages] == ["patient", "doctor"]
    assert all(message[1] for message in messages)
    assert "completed by the doctor" in messages[0][4]
    assert "You marked" in messages[1][4]


def test_system_no_show_event_notifies_patient_and_doctor_about_30_minute_rule():
    data = {
        "appointmentId": "appointment-no-show-1",
        "patientUserId": "patient-user-1",
        "doctorUserId": "doctor-user-1",
        "doctorName": "Example Doctor",
        "patientName": "Example Patient",
        "consultationType": "General Consultation",
        "localStart": "Fri 04 Dec 2026, 10:00",
        "timezone": "Asia/Kolkata",
        "markedBy": "system",
    }
    messages, entity, label = notification_handler.no_show(data)
    assert entity == "appointment-no-show-1"
    assert label == "no-show"
    assert [message[0] for message in messages] == ["patient", "doctor"]
    assert all(message[1] for message in messages)
    assert all("30 minutes" in message[4] for message in messages)
    assert all("No refund applies" in message[4] for message in messages)


def test_doctor_marked_no_show_notification_does_not_claim_automatic_rule():
    data = {
        "appointmentId": "appointment-no-show-2",
        "patientUserId": "patient-user-2",
        "doctorUserId": "doctor-user-2",
        "doctorName": "Example Doctor",
        "patientName": "Example Patient",
        "consultationType": "General Consultation",
        "localStart": "Fri 04 Dec 2026, 10:00",
        "timezone": "Asia/Kolkata",
        "markedBy": "doctor",
    }
    messages, _entity, _label = notification_handler.no_show(data)
    assert "by the doctor" in messages[0][4]
    assert "30 minutes" not in messages[0][4]


def test_completed_and_no_show_events_are_registered_with_notification_handler():
    assert notification_handler.BUILDERS[events.COMPLETED] is notification_handler.completed
    assert notification_handler.BUILDERS[events.NO_SHOW] is notification_handler.no_show


def test_every_builder_message_carries_a_details_list():
    data = {
        "appointmentId": "a-1", "patientUserId": "p", "doctorUserId": "d", "doctorName": "Rao",
        "patientName": "Ravi", "consultationType": "General", "localStart": "Sat 05 Dec 2026, 10:00",
        "timezone": "Asia/Kolkata", "fee": "500", "refundAmount": "500", "refundPercent": 100,
        "cancelledBy": "patient", "markedBy": "system",
    }
    for name in ("AppointmentBooked", "AppointmentRescheduled", "AppointmentCancelled",
                 "AppointmentCompleted", "AppointmentNoShow"):
        messages, _e, _l = notification_handler.BUILDERS[name](data)
        for message in messages:
            assert len(message) == 6
            assert message[5] and all(len(row) == 2 for row in message[5])
    labels = [label for label, _v in notification_handler.booked(data)[0][0][5]]
    assert {"Doctor", "Consultation", "Date and time", "Fee"} <= set(labels)
