
"""Idempotent SNS dispatch to individual patient and doctor topics."""

import hashlib
import os
import time

from botocore.exceptions import ClientError

from . import config, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
STALE_AFTER_SECONDS = 900


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _user_topic(recipient, recipient_user_id):
    """Resolve a deterministic, individual SNS topic for a user."""
    if recipient not in ("patient", "doctor"):
        raise ValueError(f"Unsupported notification recipient: {recipient}")

    if not recipient_user_id:
        raise ValueError("recipient_user_id is required")

    prefix = os.environ["USER_TOPIC_NAME_PREFIX"].strip()
    if not prefix:
        raise ValueError("USER_TOPIC_NAME_PREFIX cannot be empty")

    # Hash the user ID so topic names contain no personal information.
    user_hash = hashlib.sha256(
        str(recipient_user_id).encode("utf-8")
    ).hexdigest()[:32]

    topic_name = f"{prefix}-{recipient}-{user_hash}"

    response = config.client("sns").create_topic(Name=topic_name)
    return response["TopicArn"]


def _claim(table, dispatch_key, entity_id, event_type, recipient):
    now = int(time.time())

    try:
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression=(
                "SET entityId = :entity, eventType = :event, "
                "recipient = :recipient, #status = :in_progress, "
                "createdAt = if_not_exists(createdAt, :now), "
                "lastAttemptAt = :now, "
                "retryCount = if_not_exists(retryCount, :zero) "
                "ADD attemptCount :one"
            ),
            ConditionExpression=(
                "attribute_not_exists(dispatchKey) OR "
                "#status = :failed OR "
                "(#status = :in_progress AND lastAttemptAt < :stale)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":entity": entity_id,
                ":event": event_type,
                ":recipient": recipient,
                ":in_progress": "IN_PROGRESS",
                ":failed": "FAILED",
                ":now": now,
                ":stale": now - STALE_AFTER_SECONDS,
                ":zero": 0,
                ":one": 1,
            },
        )
        return True

    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == (
            "ConditionalCheckFailedException"
        ):
            return False
        raise


def _mark_failed(table, dispatch_key, error):
    table.update_item(
        Key={"dispatchKey": dispatch_key},
        UpdateExpression=(
            "SET #status = :failed, lastAttemptAt = :now, "
            "lastError = :error ADD retryCount :one"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":failed": "FAILED",
            ":now": int(time.time()),
            ":error": str(error)[:1000],
            ":one": 1,
        },
    )


def _mark_sent(table, dispatch_key):
    now = int(time.time())

    table.update_item(
        Key={"dispatchKey": dispatch_key},
        UpdateExpression=(
            "SET #status = :sent, sentAt = :now, "
            "lastAttemptAt = :now REMOVE lastError"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":sent": "SENT",
            ":now": now,
        },
    )


def _clean_details(details):
    rows = []

    for label, value in details or ():
        if value is None or str(value).strip() == "":
            continue

        rows.append((
            " ".join(str(label).split()),
            " ".join(str(value).split()),
        ))

    return rows


def format_message(subject, message, details=None):
    lines = [" ".join(subject.split()), "", message]
    rows = _clean_details(details)

    if rows:
        width = max(len(label) for label, _ in rows)
        lines += ["", "Details", "-------"]
        lines += [
            f"{label.ljust(width)} : {value}"
            for label, value in rows
        ]

    lines += [
        "",
        "Please sign in to your MediSlot account to view "
        "your appointment details or take any required action.",
        "",
        "This is an automated message from MediSlot. Please do not reply.",
    ]

    return "\n".join(lines)


def send(
    dispatch_key,
    entity_id,
    event_type,
    recipient,
    recipient_user_id,
    subject,
    message,
    details=None,
):
    """Publish one notification to the individual user's SNS topic."""

    if recipient not in ("patient", "doctor"):
        raise ValueError(
            f"Unsupported notification recipient: {recipient}"
        )

    if not recipient_user_id:
        raise ValueError("recipient_user_id is required")

    table = config.table(LOG_TABLE)

    if not _claim(
        table, dispatch_key, entity_id, event_type, recipient
    ):
        logs.info(
            "notification already sent",
            dispatchKey=dispatch_key,
        )
        return False

    try:
        topic_arn = _user_topic(recipient, recipient_user_id)

        config.client("sns").publish(
            TopicArn=topic_arn,
            Subject=" ".join(subject.split())[:100],
            Message=format_message(subject, message, details),
            MessageAttributes={
                "eventType": {
                    "DataType": "String",
                    "StringValue": event_type,
                },
                "recipientRole": {
                    "DataType": "String",
                    "StringValue": recipient,
                },
                "recipientUserId": {
                    "DataType": "String",
                    "StringValue": str(recipient_user_id),
                },
            },
        )

    except Exception as exc:
        _mark_failed(table, dispatch_key, exc)
        logs.metric("NotificationFailures")
        raise

    _mark_sent(table, dispatch_key)
    logs.metric("NotificationsDispatched")

    logs.info(
        "SNS notification published",
        dispatchKey=dispatch_key,
        eventType=event_type,
        recipient=recipient,
        recipientUserId=str(recipient_user_id),
    )

    return True
