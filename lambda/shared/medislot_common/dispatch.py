"""Idempotent SNS dispatch to individual MediSlot users."""

import re
import time

from botocore.exceptions import ClientError

from . import config, db, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
STALE_AFTER_SECONDS = 900


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _get_user_email(recipient_user_id):
    """Return the registered email address for a MediSlot user."""
    row = db.fetch_one(
        """
        SELECT email
        FROM users
        WHERE user_id = %s
          AND is_active = 1
        LIMIT 1
        """,
        (recipient_user_id,),
    )

    email = (row or {}).get("email")
    if not email or not str(email).strip():
        raise ValueError(
            f"No active email address found for user {recipient_user_id}"
        )

    return str(email).strip().lower()


def _topic_name(recipient_user_id):
    """Build a deterministic topic name without exposing email addresses."""
    user_id = str(recipient_user_id).strip()

    # SNS topic names permit alphanumeric characters, hyphens and underscores.
    safe_user_id = re.sub(r"[^A-Za-z0-9_-]", "-", user_id).strip("-_")
    if not safe_user_id:
        raise ValueError("Invalid recipient_user_id")

    name = f"medislot-{config.environment()}-user-{safe_user_id}"

    if len(name) > 256:
        raise ValueError("SNS topic name exceeds the 256-character limit")

    return name


def ensure_user_topic(recipient_user_id):
    """Create/retrieve the user's SNS topic and ensure their email subscription."""
    if not recipient_user_id:
        raise ValueError("recipient_user_id is required")

    email = _get_user_email(recipient_user_id)
    sns = config.client("sns")

    response = sns.create_topic(
        Name=_topic_name(recipient_user_id),
        Tags=[
            {"Key": "Project", "Value": "MediSlot"},
            {"Key": "Environment", "Value": config.environment()},
        ],
    )
    topic_arn = response["TopicArn"]

    # Do not create duplicate subscriptions for the same email endpoint.
    next_token = None
    while True:
        args = {"TopicArn": topic_arn}
        if next_token:
            args["NextToken"] = next_token

        subscriptions = sns.list_subscriptions_by_topic(**args)

        for subscription in subscriptions.get("Subscriptions", []):
            if (
                subscription.get("Endpoint", "").strip().lower() == email
                and subscription.get("Protocol") == "email"
            ):
                return topic_arn

        next_token = subscriptions.get("NextToken")
        if not next_token:
            break

    sns.subscribe(
        TopicArn=topic_arn,
        Protocol="email",
        Endpoint=email,
        ReturnSubscriptionArn=True,
    )

    return topic_arn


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
        raise ValueError(f"Unsupported notification recipient: {recipient}")

    if not recipient_user_id:
        raise ValueError("recipient_user_id is required")

    table = config.table(LOG_TABLE)

    if not _claim(
        table, dispatch_key, entity_id, event_type, recipient
    ):
        logs.info("notification already sent", dispatchKey=dispatch_key)
        return False

    try:
        topic_arn = ensure_user_topic(recipient_user_id)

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
