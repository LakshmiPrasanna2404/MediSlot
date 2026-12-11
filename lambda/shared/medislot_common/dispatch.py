"""Idempotent SNS dispatch with attempt tracking.

One item per notification in the dispatch-log table (key: dispatchKey). The item
records ``status``, ``attemptCount`` (every attempt) and ``retryCount`` (failed
attempts). A failed item stays in DynamoDB, so a retry increments the counters
without publishing a notification that is already SENT.

An attempt that was claimed but never finished (the Lambda crashed or timed out
between the claim and the SENT/FAILED write) is reclaimed once it is older than
STALE_AFTER_SECONDS, so it cannot stay IN_PROGRESS forever.

The SNS message is structured text: a summary sentence followed by a Details
block of "Label : value" lines. Subscribers (e-mail, SMS) receive it as is.
"""

import os
import time

from botocore.exceptions import ClientError

from . import config, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
TOPICS = {"patient": "PATIENT_TOPIC_ARN", "doctor": "DOCTOR_TOPIC_ARN"}
STALE_AFTER_SECONDS = 900  # longer than any Lambda timeout in this project


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _claim(table, dispatch_key, entity_id, event_type, recipient):
    """Atomically create a first attempt, or reclaim a FAILED (or abandoned IN_PROGRESS) item."""
    now = int(time.time())
    try:
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression=(
                "SET entityId = :entity, eventType = :event, recipient = :recipient, "
                "#status = :in_progress, createdAt = if_not_exists(createdAt, :now), "
                "lastAttemptAt = :now, retryCount = if_not_exists(retryCount, :zero) "
                "ADD attemptCount :one"
            ),
            ConditionExpression=(
                "attribute_not_exists(dispatchKey) OR #status = :failed OR "
                "(#status = :in_progress AND lastAttemptAt < :stale)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":entity": entity_id, ":event": event_type, ":recipient": recipient,
                ":in_progress": "IN_PROGRESS", ":failed": "FAILED",
                ":now": now, ":stale": now - STALE_AFTER_SECONDS, ":zero": 0, ":one": 1,
            },
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _mark_failed(table, dispatch_key, error):
    table.update_item(
        Key={"dispatchKey": dispatch_key},
        UpdateExpression="SET #status = :failed, lastAttemptAt = :now, lastError = :error ADD retryCount :one",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":failed": "FAILED", ":now": int(time.time()),
            ":error": str(error)[:1000], ":one": 1,
        },
    )


def _mark_sent(table, dispatch_key):
    now = int(time.time())
    table.update_item(
        Key={"dispatchKey": dispatch_key},
        UpdateExpression="SET #status = :sent, sentAt = :now, lastAttemptAt = :now REMOVE lastError",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":sent": "SENT", ":now": now},
    )


def _clean_details(details):
    """Keep (label, value) pairs that have a value, as plain single-line strings."""
    rows = []
    for label, value in details or ():
        if value is None or str(value).strip() == "":
            continue
        rows.append((" ".join(str(label).split()), " ".join(str(value).split())))
    return rows


def format_message(subject, message, details=None):
    """Structured plain text: title, summary, aligned Details block, sign-in note."""
    lines = [" ".join(subject.split()), "", message]
    rows = _clean_details(details)
    if rows:
        width = max(len(label) for label, _ in rows)
        lines += ["", "Details", "-------"]
        lines += [f"{label.ljust(width)} : {value}" for label, value in rows]
    lines += ["", "Please sign in to your MediSlot account to view your appointment details or take any required action.",
              "", "This is an automated message from MediSlot. Please do not reply."]
    return "\n".join(lines)


def send(dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message, details=None):
    """Publish one structured notification to the recipient's SNS topic, once.

    Returns True if it was published now, False if it was already sent (or is being
    sent by another invocation). A failed publish is recorded and re-raised so
    EventBridge retries the event.
    """
    if recipient not in TOPICS:
        raise ValueError(f"Unsupported notification recipient: {recipient}")

    table = config.table(LOG_TABLE)
    if not _claim(table, dispatch_key, entity_id, event_type, recipient):
        logs.info("notification already sent", dispatchKey=dispatch_key)
        return False
    try:
        config.client("sns").publish(
            TopicArn=os.environ[TOPICS[recipient]],
            Subject=" ".join(subject.split())[:100],
            Message=format_message(subject, message, details),
            MessageAttributes={
                "eventType": {"DataType": "String", "StringValue": event_type},
                "recipientRole": {"DataType": "String", "StringValue": recipient},
                "recipientUserId": {"DataType": "String", "StringValue": str(recipient_user_id or "unknown")},
            },
        )
    except Exception as exc:
        _mark_failed(table, dispatch_key, exc)
        logs.metric("NotificationFailures")
        raise
    _mark_sent(table, dispatch_key)
    logs.metric("NotificationsDispatched")
    logs.info("SNS notification published", dispatchKey=dispatch_key, eventType=event_type, recipient=recipient)
    return True
