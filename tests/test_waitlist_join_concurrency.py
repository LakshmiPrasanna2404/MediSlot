
"""Concurrent patient joins for POST /slots/{slotId}/waitlist.

These tests exercise the real join handler and DynamoDB operations using Moto.
The MySQL transaction/profile lookup is stubbed; use a MySQL integration test
for end-to-end verification of SELECT ... FOR UPDATE and the per-patient cap.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from types import SimpleNamespace

import boto3
from moto import mock_aws

from medislot_common import config
from medislot_common.http import APIError
from waitlist import handler


SLOT_ID = "doctor-1#2099-01-01T10:00:00Z"
START_TIME = "2099-01-01T10:00:00Z"


class FakeCursor:
    """Small cursor stub for the SQL checks performed by join()."""

    def execute(self, *_args, **_kwargs):
        return None

    def fetchone(self):
        # The test fixture has no confirmed appointment for any patient.
        return None


@contextmanager
def fake_transaction():
    # Deliberately does not serialize callers: DynamoDB's conditional write
    # and atomic counter are exercised under concurrent handler invocations.
    yield FakeCursor()


def _create_tables(monkeypatch):
    monkeypatch.setenv("SLOTS_TABLE", "doctor-slots")
    monkeypatch.setenv("WAITLIST_TABLE", "waitlist")
    monkeypatch.setenv("HOLD_OFFERS_TABLE", "hold-offers")
    monkeypatch.setenv("SEATS_TABLE", "seats")
    monkeypatch.setenv("CONFIG_WAITLIST_MAX_PER_PATIENT", "5")

    config.reset_caches()

    dynamodb = boto3.resource(
        "dynamodb",
        region_name="us-east-1",
    )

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
        KeySchema=[
            {"AttributeName": "offerId", "KeyType": "HASH"},
        ],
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
            "endTime": "2099-01-01T10:30:00Z",
            "status": "OPEN",
            "capacity": 1,
            "bookedCount": 1,
            "heldCount": 0,
            "version": 1,
            "queueCounter": 0,
            "consultationTypeId": 1,
            "timezone": "Asia/Kolkata",
        }
    )

    return slots_table, waitlist_table


def _configure_handler(monkeypatch):
    monkeypatch.setattr(
        handler,
        "identity",
        lambda event, _role: SimpleNamespace(
            user_id=event["patient_id"],
        ),
    )

    monkeypatch.setattr(
        handler,
        "path_param",
        lambda event, _name: event["slot_id"],
    )

    monkeypatch.setattr(
        handler.db,
        "transaction",
        fake_transaction,
    )

    monkeypatch.setattr(
        handler.profiles,
        "require_patient",
        lambda _cursor, user_id: {"patient_id": user_id},
    )

    monkeypatch.setattr(
        handler.events,
        "publish",
        lambda *_args, **_kwargs: None,
    )

    monkeypatch.setattr(
        handler.logs,
        "metric",
        lambda *_args, **_kwargs: None,
    )

    monkeypatch.setattr(
        handler.logs,
        "info",
        lambda *_args, **_kwargs: None,
    )


def _event(patient_id):
    return {
        "patient_id": patient_id,
        "slot_id": SLOT_ID,
    }


@mock_aws
def test_simultaneous_duplicate_joins_create_only_one_entry(monkeypatch):
    """Two concurrent requests by one patient cannot create duplicate entries."""

    _, table = _create_tables(monkeypatch)
    _configure_handler(monkeypatch)

    barrier = Barrier(2)

    def join():
        barrier.wait()
        return handler.join(_event("patient-1"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(join),
            pool.submit(join),
        ]

        successes = []
        errors = []

        for future in futures:
            try:
                successes.append(future.result())
            except APIError as exc:
                errors.append(exc)

    entries = table.scan()["Items"]

    assert len(successes) == 1
    assert successes[0][0] == 201

    assert len(errors) == 1
    assert errors[0].status == 409

    assert len(entries) == 1
    assert entries[0]["patientId"] == "patient-1"
    assert entries[0]["status"] == "WAITING"


@mock_aws
def test_concurrent_different_patients_receive_unique_queue_orders(monkeypatch):
    """Concurrent joins by different patients receive unique atomic queue numbers."""

    _, table = _create_tables(monkeypatch)
    _configure_handler(monkeypatch)

    patient_ids = [
        f"patient-{number}"
        for number in range(1, 9)
    ]

    barrier = Barrier(len(patient_ids))

    def join(patient_id):
        barrier.wait()
        return handler.join(_event(patient_id))

    with ThreadPoolExecutor(max_workers=len(patient_ids)) as pool:
        futures = [
            pool.submit(join, patient_id)
            for patient_id in patient_ids
        ]

        results = [
            future.result()
            for future in futures
        ]

    entries = table.scan()["Items"]

    queue_orders = [
        entry["queueOrder"]
        for entry in entries
    ]

    assert all(
        status_code == 201
        for status_code, _body in results
    )

    assert len(entries) == len(patient_ids)
    assert len(set(queue_orders)) == len(patient_ids)

    assert sorted(queue_orders) == list(
        range(1, len(patient_ids) + 1)
    )

    assert {
        entry["patientId"]
        for entry in entries
    } == set(patient_ids)

    assert all(
        entry["status"] == "WAITING"
        for entry in entries
    )
