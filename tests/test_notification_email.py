"""Notification dispatch and blackout event construction."""

from availability import handler as availability_handler
from notification import handler as notification_handler

from medislot_common import config, db, dispatch, events, slots


class _Table:
    def __init__(self):
        self.items = set()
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
                "recipient": values[":recipient"], "channel": values[":channel"],
                "status": values[":in_progress"],
                "lastAttemptAt": values[":now"],
            })
            record["attemptCount"] += 1
            self.items.add(key)
        elif "ADD retryCount" in UpdateExpression:
            record = record or {"retryCount": 0, "attemptCount": 0}
            record.update({"status": values[":failed"], "lastError": values[":error"]})
            record["retryCount"] += 1
        elif "REMOVE lastError" in UpdateExpression:
            record.update({"status": values[":sent"], "sentAt": values[":now"]})
            record.pop("lastError", None)
        self.records[key] = record




class _Cursor:
    def execute(self, *_args):
        pass

    def fetchone(self):
        return {"email": "patient@example.com"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Connection:
    def cursor(self):
        return _Cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_dispatch_sends_sns_and_ses_once_each(monkeypatch):
    monkeypatch.setenv("PATIENT_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:patient-topic")
    monkeypatch.setenv("SES_FROM_EMAIL", "verified@example.com")
    table = _Table()
    sns, ses = _Client(), _Client()
    monkeypatch.setattr(config, "table", lambda _name: table)
    monkeypatch.setattr(config, "client", lambda service: {"sns": sns, "ses": ses}[service])
    monkeypatch.setattr(db, "connection", lambda: _Connection())

    args = (
        "appointment-1#booked#patient", "appointment-1", "AppointmentBooked", "patient",
        "user-1", "Appointment confirmed", "Your appointment is confirmed.",
    )
    assert dispatch.send(*args) is True
    assert dispatch.send(*args) is False
    assert len(sns.calls) == 1
    assert len(ses.calls) == 1
    assert ses.calls[0]["Destination"]["ToAddresses"] == ["patient@example.com"]
    assert ses.calls[0]["Source"] == "verified@example.com"
    assert "Html" in ses.calls[0]["Message"]["Body"]
    assert "MediSlot" in ses.calls[0]["Message"]["Body"]["Html"]["Data"]
    assert table.records["appointment-1#booked#patient"]["status"] == "SENT"
    assert table.records["appointment-1#booked#patient"]["channel"] == "SNS"
    assert table.records["appointment-1#booked#patient#email"]["channel"] == "EMAIL"
    assert table.records["appointment-1#booked#patient"]["retryCount"] == 0
    assert table.records["appointment-1#booked#patient"]["attemptCount"] == 1
    assert table.records["appointment-1#booked#patient#email"]["status"] == "SENT"
    assert "appointment-1#booked#patient#email" in table.items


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


class _Client:
    def __init__(self):
        self.calls = []

    def publish(self, **kwargs):
        self.calls.append(kwargs)

    def send_email(self, **kwargs):
        self.calls.append(kwargs)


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


def _setup(monkeypatch, sns=None, ses=None):
    monkeypatch.setenv("PATIENT_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:patient-topic")
    monkeypatch.setenv("SES_FROM_EMAIL", "verified@example.com")
    table = _Table()
    sns, ses = sns or _Client(), ses or _Client()
    monkeypatch.setattr(config, "table", lambda _name: table)
    monkeypatch.setattr(config, "client", lambda service: {"sns": sns, "ses": ses}[service])
    monkeypatch.setattr(db, "connection", lambda: _Connection())
    return table, sns, ses


_ARGS = ("appointment-9#booked#patient", "appointment-9", "AppointmentBooked", "patient",
         "user-1", "Appointment confirmed", "Your appointment is confirmed.")


def test_retry_count_increases_on_each_failure_and_stays_after_success(monkeypatch):
    import pytest

    class _FailingSes(_Client):
        def send_email(self, **kwargs):
            raise RuntimeError("ses down")

    table, sns, _ses = _setup(monkeypatch, ses=_FailingSes())
    email_key = "appointment-9#booked#patient#email"
    for expected in (1, 2):
        with pytest.raises(RuntimeError):
            dispatch.send(*_ARGS)
        assert table.records[email_key]["status"] == "FAILED"
        assert table.records[email_key]["retryCount"] == expected
        assert table.records[email_key]["attemptCount"] == expected
    assert len(sns.calls) == 1  # SNS was already SENT and is not repeated
    assert table.records["appointment-9#booked#patient"]["retryCount"] == 0

    healthy = _Client()
    monkeypatch.setattr(config, "client", lambda service: {"sns": sns, "ses": healthy}[service])
    assert dispatch.send(*_ARGS) is True
    assert table.records[email_key]["status"] == "SENT"
    assert table.records[email_key]["attemptCount"] == 3
    assert table.records[email_key]["retryCount"] == 2
    assert "lastError" not in table.records[email_key]


def test_abandoned_in_progress_attempt_is_reclaimed_after_the_stale_window(monkeypatch):
    table, _sns, ses = _setup(monkeypatch)
    table.records["appointment-9#booked#patient"] = {
        "status": "IN_PROGRESS", "retryCount": 0, "attemptCount": 1,
        "lastAttemptAt": 1,  # long ago: the earlier Lambda never finished
    }
    assert dispatch.send(*_ARGS) is True
    assert table.records["appointment-9#booked#patient"]["status"] == "SENT"
    assert table.records["appointment-9#booked#patient"]["attemptCount"] == 2
    assert len(ses.calls) == 1


def test_recent_in_progress_attempt_is_not_duplicated(monkeypatch):
    import time
    table, sns, _ses = _setup(monkeypatch)
    table.records["appointment-9#booked#patient"] = {
        "status": "IN_PROGRESS", "retryCount": 0, "attemptCount": 1, "lastAttemptAt": int(time.time()),
    }
    dispatch.send(*_ARGS)
    assert sns.calls == []  # another invocation is still sending this channel


def test_email_is_structured_with_a_details_table_and_escapes_values(monkeypatch):
    _table, _sns, ses = _setup(monkeypatch)
    details = [("Doctor", "Dr. <b>Rao</b>"), ("Date and time", "Sat 05 Dec 2026, 10:00 (Asia/Kolkata)"),
               ("Reason", ""), ("Fee", None)]
    dispatch.send(*_ARGS, details)
    body = ses.calls[0]["Message"]["Body"]
    page, text = body["Html"]["Data"], body["Text"]["Data"]
    assert ">Details<" in page and "Date and time" in page
    assert "Dr. &lt;b&gt;Rao&lt;/b&gt;" in page and "<b>Rao</b>" not in page
    assert "Reason" not in page and "Fee" not in page  # empty rows are dropped
    assert "Details\n-------" in text
    assert "Doctor        : Dr. <b>Rao</b>" in text
    assert text.startswith("MediSlot | Appointment notification")
    assert "automated message" in text


def test_email_without_details_still_renders():
    page = dispatch._email_html("Hello", "Body text")
    assert "Body text" in page and ">Details<" not in page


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
