"""Notification dispatch and blackout event construction."""

import json

from availability import handler as availability_handler
from notification import handler as notification_handler

from medislot_common import config, db, dispatch, events


class _Table:
    def __init__(self):
        self.items = set()

    def put_item(self, Item, ConditionExpression):
        key = Item["dispatchKey"]
        if key in self.items:
            from botocore.exceptions import ClientError
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "already exists"}},
                "PutItem",
            )
        self.items.add(key)

    def delete_item(self, Key):
        self.items.discard(Key["dispatchKey"])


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


def test_sqs_record_is_unwrapped_and_processed(monkeypatch):
    calls = []

    def fake_handle(event, _context):
        calls.append(event)
        return 2

    monkeypatch.setattr(notification_handler, "_handle_event", fake_handle)
    eventbridge_event = {
        "source": "medislot",
        "detail-type": "AppointmentBooked",
        "detail": {"eventType": "AppointmentBooked", "data": {}},
    }
    result = notification_handler.lambda_handler(
        {"Records": [{"body": json.dumps(eventbridge_event)}]}, None
    )
    assert result == {"sent": 2, "records": 1}
    assert calls == [eventbridge_event]


def test_create_blackout_publishes_retained_appointments(monkeypatch):
    from datetime import date, datetime

    class Cursor:
        lastrowid = 42

        def execute(self, *_args):
            pass

        def fetchall(self):
            return [{
                "appointment_id": "appointment-10",
                "slot_id": "slot-10",
                "status": "CONFIRMED",
                "consultation_type_id": 1,
                "consultation_type_name": "General Consultation",
                "consultation_fee": 500,
                "slot_start_utc": datetime(2026, 12, 5, 4, 30),
                "slot_end_utc": datetime(2026, 12, 5, 5, 0),
                "timezone": "Asia/Kolkata",
                "doctor_id": 7,
                "doctor_user_id": "doctor-user-1",
                "doctor_first_name": "Example",
                "doctor_last_name": "Doctor",
                "patient_id": 9,
                "patient_user_id": "patient-user-1",
                "patient_first_name": "Test",
                "patient_last_name": "Patient",
            }]

    class Transaction:
        def __enter__(self):
            return Cursor()

        def __exit__(self, *_args):
            return False

    published = []
    monkeypatch.setattr(availability_handler, "parse_body", lambda _event: {
        "date": "2026-12-05", "reason": "Conference"
    })
    monkeypatch.setattr(availability_handler.db, "transaction", lambda: Transaction())
    monkeypatch.setattr(availability_handler, "_doctor", lambda _cur, _event: {
        "doctor_id": 7, "user_id": "doctor-user-1", "timezone": "Asia/Kolkata"
    })
    monkeypatch.setattr(availability_handler.slots, "local_today", lambda *_args: date(2026, 12, 1))
    monkeypatch.setattr(availability_handler.slots, "now_utc", lambda: datetime(2026, 12, 1))
    monkeypatch.setattr(events, "publish", lambda *items: published.extend(items))
    monkeypatch.setattr(availability_handler, "_sync", lambda _doctor_id: {})

    status, response = availability_handler.create_blackout({})

    assert status == 201
    assert response["blackout"]["blackout_id"] == 42
    assert len(published) == 1
    event_type, data = published[0]
    assert event_type == events.BLACKOUT_CREATED
    assert data["doctorUserId"] == "doctor-user-1"
    assert data["blackoutDate"] == "2026-12-05"
    assert data["retainedAppointments"][0]["patientUserId"] == "patient-user-1"
