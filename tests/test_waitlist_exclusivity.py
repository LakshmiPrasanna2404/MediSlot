
"""One freed seat creates one live offer, not one offer per waiting patient."""

import boto3
from moto import mock_aws
from waitlist_processor import handler

from medislot_common import config


@mock_aws
def test_one_freed_seat_produces_only_one_live_waitlist_offer(monkeypatch):
    names = {
        "SLOTS_TABLE": "doctor-slots",
        "SEATS_TABLE": "seats",
        "WAITLIST_TABLE": "waitlist",
        "HOLD_OFFERS_TABLE": "hold-offers",
    }

    for key, value in names.items():
        monkeypatch.setenv(key, value)

    monkeypatch.setenv("CONFIG_BOOKING_RETRY_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("CONFIG_BOOKING_RETRY_BASE_MS", "1")
    monkeypatch.setenv("CONFIG_WAITLIST_HOLD_MINUTES", "15")

    config.reset_caches()

    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")

    slots = dynamodb.create_table(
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

    waitlist = dynamodb.create_table(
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
        BillingMode="PAY_PER_REQUEST",
    )

    offers = dynamodb.create_table(
        TableName="hold-offers",
        KeySchema=[
            {"AttributeName": "offerId", "KeyType": "HASH"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "offerId", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    slot_id = "doctor-1#2099-01-01T10:00:00Z"

    slots.put_item(
        Item={
            "doctorId": "doctor-1",
            "startTime": "2099-01-01T10:00:00Z",
            "slotId": slot_id,
            "status": "OPEN",
            "capacity": 1,
            "bookedCount": 0,
            "heldCount": 0,
            "version": 1,
        }
    )

    waitlist.put_item(
        Item={
            "slotId": slot_id,
            "patientId": "patient-1",
            "queueOrder": 1,
            "status": "WAITING",
            "startTime": "2099-01-01T10:00:00Z",
        }
    )

    waitlist.put_item(
        Item={
            "slotId": slot_id,
            "patientId": "patient-2",
            "queueOrder": 2,
            "status": "WAITING",
            "startTime": "2099-01-01T10:00:00Z",
        }
    )

    waitlist.put_item(
        Item={
            "slotId": slot_id,
            "patientId": "patient-3",
            "queueOrder": 3,
            "status": "WAITING",
            "startTime": "2099-01-01T10:00:00Z",
        }
    )

    monkeypatch.setattr(
        handler.schedules,
        "for_offer",
        lambda *_args, **_kwargs: None,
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

    issued = handler.process_slot(slot_id)

    slot = slots.get_item(
        Key={
            "doctorId": "doctor-1",
            "startTime": "2099-01-01T10:00:00Z",
        }
    )["Item"]

    first = waitlist.get_item(
        Key={"slotId": slot_id, "patientId": "patient-1"}
    )["Item"]

    second = waitlist.get_item(
        Key={"slotId": slot_id, "patientId": "patient-2"}
    )["Item"]

    third = waitlist.get_item(
        Key={"slotId": slot_id, "patientId": "patient-3"}
    )["Item"]

    live = offers.scan(Select="COUNT")["Count"]

    assert len(issued) == 1
    assert live == 1
    assert slot["heldCount"] == 1
    assert first["status"] == "OFFERED"
    assert second["status"] == "WAITING"
    assert third["status"] == "WAITING"

    config.reset_caches()
