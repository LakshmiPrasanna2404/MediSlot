"""Notification dispatch and blackout event construction."""

from notification import handler as notification_handler

from medislot_common import config, db, dispatch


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
