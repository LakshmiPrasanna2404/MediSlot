
"""Concurrency tests for POST /slots/{slotId}/waitlist.

Run with:
    pytest -q tests/test_waitlist_join_concurrency.py
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Barrier, Lock

import boto3
import pytest
from moto import mock_aws

from waitlist import handler
from medislot_common import config, waitlist
from medislot_common.http import APIError


SLOT_ID = "doctor-1#2099-01-01T10:00:00Z"
START_TIME = "2099-01-01T10:00:00Z"


class FakeCursor:
    """Minimal cursor for the SQL statements used by join()."""

    def execute(self, *_args, **_kwargs):
        pass

    def fetchone(self):
        # No existing confirmed appointment.
        return None


@contextmanager
def fake_transaction(lock):
    """Serialize the mocked patient transaction, like the row lock in MySQL."""
    with lock:
        yield FakeCursor()


def create_test_tables(monkeypatch):
    table_names = {
        "SLOTS_TABLE": "doctor-slots",
        "WAITLIST_TABLE": "waitlist",
        "HOLD_OFFERS_TABLE": "hold-offers",
        "SEATS_TABLE": "seats",
    }

    for env_name, table_name in table_names.items():
        monkeypatch.setenv(env_name, table_name)

    monkeypatch.setenv("CONFIG_WAITLIST_MAX_PER_PATIENT", "5")

    config.reset_caches()

    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")

    slots_table = dynamodb.create_table(
        TableName="doctor-slots",
        KeySchema=[
            {"AttributeName": "doctorId", "KeyType": "HASH"},
            {"AttributeName": "startTime", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "doctorId", "AttributeType": "S"},
            {"AttributeName": "startTime", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    waitlist_table = dynamodb.create_table(
        TableName="waitlist",
        KeySchema=[
            {"AttributeName": "slotId", "KeyType": "HASH"},
            {"AttributeName": "patientId", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "slotId", "AttributeType": "S"},
            {"AttributeName": "patientId", "AttributeType": "S"},
            {"AttributeName": "queueOrder", "AttributeType": "N"},
        ],
        LocalSecondaryIndexes=[
            {
                "IndexName": "LSI_QueueOrder",
                "KeySchema": [
                    {"AttributeName": "slotId", "KeyType": "HASH"},
                    {"AttributeName": "queueOrder", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "GSI_Patient_Waitlists",
                "KeySchema": [
                    {"AttributeName": "patientId", "KeyType": "HASH"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    dynamodb.create_table(
        TableName="hold-offers",
        KeySchema=[{"AttributeName": "offerId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "offerId", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    dynamodb.create_table(
        TableName="seats",
        KeySchema=[
            {"AttributeName": "slotId", "KeyType": "HASH"},
            {"AttributeName": "patientId", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "slotId", "AttributeType": "S"},
            {"AttributeName": "patientId", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    slots_table.put_item(
        Item={
            "doctorId": "doctor-1",
            "startTime": START_TIME,
            "slotId": SLOT_ID,
            "status": "OPEN",
            "capacity": 1,
            "bookedCount": 1,
            "heldCount": 0,
            "version": 1,
            "queueCounter": 0,
            "endTime": "2099-01-01T10:30:00Z",
            "consultationTypeId": 1,
            "timezone": "Asia/Kolkata",
        }
    )

    return slots_table, waitlist_table


def configure_join_handler(monkeypatch):
    # The real join handler is exercised. Only authentication and MySQL
    # are replaced because Moto does not provide an RDS MySQL server.
    transaction_lock = Lock()

    monkeypatch.setattr(
        handler,
        "identity",
        lambda event, _role: type(
            "Caller", (), {"user_id": event["test_patient_id"]}
        )(),
    )

    monkeypatch.setattr(
        handler,
        "path_param",
        lambda event, _name: event["test_slot_id"],
    )

    monkeypatch.setattr(
        handler.db,
        "transaction",
        lambda: fake_transaction(transaction_lock),
    )

    monkeypatch.setattr(
        handler.profiles,
        "require_patient",
        lambda _cursor, user_id: {"patient_id": user_id},
    )

    monkeypatch.setattr(handler.events, "publish", lambda *_a, **_kw: None)
    monkeypatch.setattr(handler.logs, "metric", lambda *_a, **_kw: None)
    monkeypatch.setattr(handler.logs, "info", lambda *_a, **_kw: None)

    return transaction_lock


def make_event(patient_id):
    return {
        "test_patient_id": patient_id,
        "test_slot_id": SLOT_ID,
    }


@mock_aws
def test_same_patient_cannot_join_same_waitlist_twice(monkeypatch):
    """Two simultaneous requests from one patient must create one entry."""

    _, waitlist_table = create_test_tables(monkeypatch)
    configure_join_handler(monkeypatch)

    barrier = Barrier(2)

    def submit_join():
        barrier.wait()
        return handler.join(make_event("patient-1"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(submit_join),
            executor.submit(submit_join),
        ]

    results = []
    errors = []

    for future in futures:
        try:
            results.append(future.result())
        except APIError as exc:
            errors.append(exc)

    entries = waitlist_table.scan()["Items"]

    assert len(results) == 1
    assert len(errors) == 1
    assert len(entries) == 1
    assert entries[0]["patientId"] == "patient-1"
    assert entries[0]["status"] == "WAITING"


@mock_aws
def test_different_patients_get_unique_queue_orders(monkeypatch):
    """Different patients joining together must get separate queue numbers."""

    _, waitlist_table = create_test_tables(monkeypatch)
    configure_join_handler(monkeypatch)

    patient_ids = [f"patient-{number}" for number in range(1, 9)]
    barrier = Barrier(len(patient_ids))

    def submit_join(patient_id):
        barrier.wait()
        return handler.join(make_event(patient_id))

    with ThreadPoolExecutor(max_workers=len(patient_ids)) as executor:
        futures = [
            executor.submit(submit_join, patient_id)
            for patient_id in patient_ids
        ]
        results = [future.result() for future in futures]

    entries = waitlist_table.scan()["Items"]
    queue_orders = [entry["queueOrder"] for entry in entries]

    assert len(results) == len(patient_ids)
    assert all(status_code == 201 for status_code, _ in results)
    assert len(entries) == len(patient_ids)
    assert len(set(queue_orders)) == len(patient_ids)
    assert sorted(queue_orders) == list(range(1, len(patient_ids) + 1))
    assert {entry["patientId"] for entry in entries} == set(patient_ids)
    assert all(entry["status"] == "WAITING" for entry in entries)
