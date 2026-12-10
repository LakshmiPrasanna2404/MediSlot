"""Idempotent SNS and SES dispatch with per-channel attempt tracking.

Each delivery channel has its own item in the single dispatch-log table. Failed
attempts remain in DynamoDB (rather than deleting the idempotency record), so a
retry can increment retryCount without resending a channel already marked SENT.
"""

import html
import os
import time

from botocore.exceptions import ClientError

from . import config, db, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
TOPICS = {"patient": "PATIENT_TOPIC_ARN", "doctor": "DOCTOR_TOPIC_ARN"}


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _claim(table, dispatch_key, entity_id, event_type, recipient):
    """Atomically create a first attempt or reclaim a previously FAILED item."""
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
            ConditionExpression="attribute_not_exists(dispatchKey) OR #status = :failed",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":entity": entity_id, ":event": event_type, ":recipient": recipient,
                ":in_progress": "IN_PROGRESS", ":failed": "FAILED", ":now": now,
                ":zero": 0, ":one": 1,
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


def _recipient_email(user_id):
    if not user_id:
        return None
    with db.connection().cursor() as cur:
        cur.execute(
            "SELECT email FROM users WHERE user_id = %s AND is_active = 1",
            (user_id,),
        )
        row = cur.fetchone()
    email = (row or {}).get("email")
    return email.strip() if isinstance(email, str) and email.strip() else None


def _email_html(subject, message):
    """Build a readable, responsive HTML email; escape all dynamic text."""
    safe_subject = html.escape(" ".join(subject.split())[:255])
    safe_message = html.escape(message).replace("\n", "<br>")
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_subject}</title></head>
<body style="margin:0;padding:24px;background:#f3f6fb;font-family:Arial,Helvetica,sans-serif;color:#1f2937;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;">
<tr><td style="padding:22px 28px;background:#155eef;color:#ffffff;border-radius:12px 12px 0 0;font-size:22px;font-weight:700;">MediSlot</td></tr>
<tr><td style="padding:28px;">
<p style="margin:0 0 8px;color:#667085;font-size:12px;font-weight:700;letter-spacing:1px;text-transform:uppercase;">Appointment notification</p>
<h1 style="margin:0 0 20px;font-size:22px;line-height:1.35;">{safe_subject}</h1>
<div style="padding:18px;background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;font-size:15px;line-height:1.7;">{safe_message}</div>
<p style="margin:22px 0 0;font-size:14px;line-height:1.6;">Please sign in to your MediSlot account to view your appointment details or take any required action.</p>
</td></tr><tr><td style="padding:18px 28px;border-top:1px solid #e5e7eb;color:#667085;font-size:12px;line-height:1.5;">This is an automated message from MediSlot. Please do not reply to this email.</td></tr>
</table></body></html>'''


def _send_email(table, dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message):
    sender = os.environ.get("SES_FROM_EMAIL", "").strip()
    if not sender:
        return False
    email = _recipient_email(recipient_user_id)
    if not email:
        logs.info("notification email skipped: recipient email unavailable", recipient=recipient,
                  recipientUserId=recipient_user_id)
        return False

    email_key = f"{dispatch_key}#email"
    if not _claim(table, email_key, entity_id, event_type, recipient):
        return False
    try:
        config.client("ses").send_email(
            Source=sender,
            Destination={"ToAddresses": [email]},
            Message={
                "Subject": {"Data": " ".join(subject.split())[:255], "Charset": "UTF-8"},
                "Body": {
                    "Text": {"Data": message, "Charset": "UTF-8"},
                    "Html": {"Data": _email_html(subject, message), "Charset": "UTF-8"},
                },
            },
        )
    except Exception as exc:
        _mark_failed(table, email_key, exc)
        logs.metric("NotificationEmailFailures")
        raise
    _mark_sent(table, email_key)
    logs.metric("NotificationEmailsDispatched")
    logs.info("notification email accepted", dispatchKey=email_key, eventType=event_type, recipient=recipient)
    return True


def send(dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message):
    """Send SNS and optional SES once each; failed channels remain retryable."""
    if recipient not in TOPICS:
        raise ValueError(f"Unsupported notification recipient: {recipient}")

    table = config.table(LOG_TABLE)
    sns_sent = False
    if _claim(table, dispatch_key, entity_id, event_type, recipient):
        try:
            config.client("sns").publish(
                TopicArn=os.environ[TOPICS[recipient]],
                Subject=" ".join(subject.split())[:100],
                Message=message,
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
        sns_sent = True
        logs.metric("NotificationsDispatched")
        logs.info("SNS notification published", dispatchKey=dispatch_key, eventType=event_type,
                  recipient=recipient)

    email_sent = _send_email(
        table, dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message
    )
    if not sns_sent and not email_sent:
        logs.info("notification already sent", dispatchKey=dispatch_key)
    return sns_sent or email_sent
