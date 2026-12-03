"""Capacity race test against the real DynamoDB seat-claim helper (Moto)."""

from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import boto3
from moto import mock_aws

from medislot_common import appointments, config
from medislot_common.http import APIError


@mock_aws
def test_twenty_concurrent_booking_claims_never_exceed_capacity(monkeypatch):
    monkeypatch.setenv("SLOTS_TABLE", "doctor-slots")
    monkeypatch.setenv("SEATS_TABLE", "seats")
    monkeypatch.setenv("CONFIG_BOOKING_RETRY_MAX_ATTEMPTS", "12")
    monkeypatch.setenv("CONFIG_BOOKING_RETRY_BASE_MS", "1")
    config.reset_caches()
    # Share one Moto-backed resource across worker threads. Creating a fresh
    # boto3 resource for every claim can give Moto separate client instances
    # during this concurrency test and make its in-memory transaction behavior
    # unreliable. Production still uses DynamoDB TransactWriteItems.
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    monkeypatch.setattr(config, "resource", lambda service: dynamodb)
    # Moto does not consistently serialize concurrent TransactWriteItems calls
    # against the same item. DynamoDB does provide serializable transactions.
    # Serialize only the Moto transaction boundary so this test exercises the
    # production helper's conditional capacity checks without emulator races.
    transaction_lock = Lock()
    transaction_client = dynamodb.meta.client
    original_transact_write_items = transaction_client.transact_write_items

    def serialized_transact_write_items(**kwargs):
        with transaction_lock:
            return original_transact_write_items(**kwargs)

    transaction_client.transact_write_items = serialized_transact_write_items

    slots = dynamodb.create_table(
        TableName="doctor-slots",
        KeySchema=[{"AttributeName": "doctorId", "KeyType": "HASH"},
                   {"AttributeName": "startTime", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "doctorId", "AttributeType": "S"},
                              {"AttributeName": "startTime", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    seats = dynamodb.create_table(
        TableName="seats",
        KeySchema=[{"AttributeName": "slotId", "KeyType": "HASH"},
                   {"AttributeName": "patientId", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "slotId", "AttributeType": "S"},
                              {"AttributeName": "patientId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    slots.put_item(Item={
        "doctorId": "doctor-1", "startTime": "2099-01-01T10:00:00Z",
        "slotId": "doctor-1#2099-01-01T10:00:00Z", "status": "OPEN",
        "capacity": 3, "bookedCount": 0, "heldCount": 0, "version": 1,
    })

    def claim(index):
        patient_id = f"patient-{index:02d}"
        try:
            appointments.claim_seat(
                "doctor-1#2099-01-01T10:00:00Z", patient_id, f"appointment-{index:02d}"
            )
            return "booked"
        except APIError as exc:
            assert exc.status == 409
            return "rejected"

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(claim, range(20)))

    slot = slots.get_item(Key={"doctorId": "doctor-1", "startTime": "2099-01-01T10:00:00Z"})["Item"]
    assert results.count("booked") == 3
    assert results.count("rejected") == 17
    assert slot["bookedCount"] == 3
    assert seats.scan(Select="COUNT")["Count"] == 3
    config.reset_caches()
