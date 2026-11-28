"""The same idempotency key returns the original booking response."""

import boto3
import pytest
from moto import mock_aws

from medislot_common import config, idempotency
from medislot_common.http import APIError


@mock_aws
def test_idempotency_replay_returns_first_response_and_rejects_changed_body(monkeypatch):
    monkeypatch.setenv("IDEMPOTENCY_TABLE", "idempotency")
    monkeypatch.setenv("CONFIG_IDEMPOTENCY_TTL_HOURS", "24")
    config.reset_caches()
    table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="idempotency",
        KeySchema=[{"AttributeName": "patientId#key", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "patientId#key", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )

    claim, replay = idempotency.begin("patient-1", "booking-key-0001", {"slot_id": "slot-a"})
    assert claim is not None and replay is None
    expected = {"appointment": {"appointment_id": "appointment-1"}}
    idempotency.finish(claim, 201, expected)

    second_claim, replay = idempotency.begin("patient-1", "booking-key-0001", {"slot_id": "slot-a"})
    assert second_claim is None
    assert replay == (201, expected)
    assert table.scan(Select="COUNT")["Count"] == 1

    with pytest.raises(APIError) as error:
        idempotency.begin("patient-1", "booking-key-0001", {"slot_id": "slot-b"})
    assert error.value.status == 422
    config.reset_caches()
