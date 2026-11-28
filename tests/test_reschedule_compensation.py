
"""A failure after moving the appointment restores the original slot."""

from contextlib import contextmanager

from reschedule_starter import handler


class Cursor:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, values):
        self.statements.append((" ".join(sql.split()), values))


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def test_release_original_failure_compensates_to_exactly_one_original_appointment(
    monkeypatch,
):
    appointment_id = "appointment-1"
    patient_id = "patient-1"
    old_slot = "doctor-1#2099-01-01T10:00:00Z"
    new_slot = "doctor-1#2099-01-02T10:00:00Z"

    old = {
        "startTime": "2099-01-01T10:00:00Z",
        "endTime": "2099-01-01T11:00:00Z",
    }

    moved_row = {
        "slot_id": new_slot,
        "status": "CONFIRMED",
        "reschedule_count": 1,
    }

    cursor = Cursor()
    released = []

    @contextmanager
    def transaction():
        yield cursor

    monkeypatch.setattr(
        handler.db,
        "connection",
        lambda: Connection(cursor),
    )
    monkeypatch.setattr(handler.db, "transaction", transaction)
    monkeypatch.setattr(
        handler.appointments,
        "load",
        lambda _cur, _id: moved_row,
    )
    monkeypatch.setattr(
        handler,
        "_slot_item",
        lambda slot_id: old if slot_id == old_slot else None,
    )
    monkeypatch.setattr(
        handler,
        "_seat",
        lambda slot_id, _patient: (
            {"slotId": old_slot} if slot_id == old_slot else None
        ),
    )
    monkeypatch.setattr(
        handler.appointments,
        "release_seat",
        lambda slot_id, _patient: released.append(slot_id) or True,
    )
    monkeypatch.setattr(
        handler.logs,
        "metric",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        handler.logs,
        "warning",
        lambda *_args, **_kwargs: None,
    )

    result = handler.compensate(
        {
            "appointmentId": appointment_id,
            "patientId": patient_id,
            "fromSlotId": old_slot,
            "targetSlotId": new_slot,
            "error": "forced release-original failure",
        }
    )

    assert result == {"outcome": "ROLLED_BACK"}
    assert len(cursor.statements) == 1

    sql, values = cursor.statements[0]

    assert "SET slot_id = %s" in sql
    assert values[0] == old_slot
    assert values[-1] == new_slot
    assert released == [new_slot]
    assert moved_row["status"] == "CONFIRMED"
