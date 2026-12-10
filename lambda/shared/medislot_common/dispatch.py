"""Idempotent SNS and SES dispatch with per-channel attempt tracking.

Each delivery channel has its own item in the single dispatch-log table (SNS
under the plain key, SES under the same key plus "#email"). Every item carries
``channel``, ``status``, ``attemptCount`` and ``retryCount``. Failed attempts
remain in DynamoDB (rather than deleting the idempotency record), so a retry
increments the counters without resending a channel already marked SENT.

An attempt that was claimed but never finished (the Lambda crashed or timed
out between the claim and the SENT/FAILED write) is reclaimed once it is older
than STALE_AFTER_SECONDS, so it cannot stay IN_PROGRESS forever.
"""

import html
import os
import time

from botocore.exceptions import ClientError

from . import config, db, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
TOPICS = {"patient": "PATIENT_TOPIC_ARN", "doctor": "DOCTOR_TOPIC_ARN"}
STALE_AFTER_SECONDS = 900  # longer than any Lambda timeout in this project
CHANNEL_SNS = "SNS"
CHANNEL_EMAIL = "EMAIL"


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _claim(table, dispatch_key, entity_id, event_type, recipient, channel):
    """Atomically create a first attempt, or reclaim a FAILED (or abandoned IN_PROGRESS) item."""
    now = int(time.time())
    try:
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression=(
                "SET entityId = :entity, eventType = :event, recipient = :recipient, channel = :channel, "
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
                ":channel": channel, ":in_progress": "IN_PROGRESS", ":failed": "FAILED",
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


def _clean_details(details):
    """Keep (label, value) pairs that have a value, as plain single-line strings."""
    rows = []
    for label, value in details or ():
        if value is None or str(value).strip() == "":
            continue
        rows.append((" ".join(str(label).split()), " ".join(str(value).split())))
    return rows


def _email_text(subject, message, details):
    """Plain-text alternative with the same structure as the HTML email."""
    lines = ["MediSlot | Appointment notification", "", " ".join(subject.split()), "", message]
    rows = _clean_details(details)
    if rows:
        width = max(len(label) for label, _ in rows)
        lines += ["", "Details", "-------"]
        lines += [f"{label.ljust(width)} : {value}" for label, value in rows]
    lines += [
        "",
        "Please sign in to your MediSlot account to view your appointment details or take any required action.",
        "",
        "This is an automated message from MediSlot. Please do not reply to this email.",
    ]
    return "\n".join(lines)


def _email_html(subject, message, details=None):
    """Structured HTML email: header, title, summary, details table, next step, footer.

    All dynamic text is HTML-escaped before it is inserted.
    """
    safe_subject = html.escape(" ".join(subject.split())[:255])
    safe_message = html.escape(message).replace("\n", "<br>")
    rows = "".join(
        '<tr><td style="padding:10px 14px;width:36%;border-top:1px solid #e5e7eb;background:#f8fafc;'
        f'color:#667085;font-size:13px;font-weight:700;vertical-align:top;">{html.escape(label)}</td>'
        '<td style="padding:10px 14px;border-top:1px solid #e5e7eb;font-size:14px;'
        f'vertical-align:top;">{html.escape(value)}</td></tr>'
        for label, value in _clean_details(details)
    )
    details_block = (
        '<p style="margin:22px 0 8px;color:#667085;font-size:12px;font-weight:700;letter-spacing:1px;'
        'text-transform:uppercase;">Details</p>'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="border:1px solid #e5e7eb;border-radius:8px;border-collapse:separate;overflow:hidden;">'
        f'{rows}</table>'
    ) if rows else ""
    return (
        '<!doctype html>\n'
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{safe_subject}</title></head>\n'
        '<body style="margin:0;padding:24px;background:#f3f6fb;font-family:Arial,Helvetica,sans-serif;'
        'color:#1f2937;">\n'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;'
        'margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;">\n'
        '<tr><td style="padding:22px 28px;background:#155eef;color:#ffffff;border-radius:12px 12px 0 0;'
        'font-size:22px;font-weight:700;">MediSlot</td></tr>\n'
        '<tr><td style="padding:28px;">\n'
        '<p style="margin:0 0 8px;color:#667085;font-size:12px;font-weight:700;letter-spacing:1px;'
        'text-transform:uppercase;">Appointment notification</p>\n'
        f'<h1 style="margin:0 0 16px;font-size:22px;line-height:1.35;">{safe_subject}</h1>\n'
        f'<p style="margin:0;font-size:15px;line-height:1.7;">{safe_message}</p>\n'
        f'{details_block}\n'
        '<p style="margin:22px 0 0;font-size:14px;line-height:1.6;">Please sign in to your MediSlot account '
        'to view your appointment details or take any required action.</p>\n'
        '</td></tr><tr><td style="padding:18px 28px;border-top:1px solid #e5e7eb;color:#667085;'
        'font-size:12px;line-height:1.5;">This is an automated message from MediSlot. '
        'Please do not reply to this email.</td></tr>\n'
        '</table></body></html>'
    )


def _send_email(table, dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message,
                details=None):
    sender = os.environ.get("SES_FROM_EMAIL", "").strip()
    if not sender:
        return False
    email = _recipient_email(recipient_user_id)
    if not email:
        logs.info("notification email skipped: recipient email unavailable", recipient=recipient,
                  recipientUserId=recipient_user_id)
        return False

    email_key = f"{dispatch_key}#email"
    if not _claim(table, email_key, entity_id, event_type, recipient, CHANNEL_EMAIL):
        return False
    try:
        config.client("ses").send_email(
            Source=sender,
            Destination={"ToAddresses": [email]},
            Message={
                "Subject": {"Data": " ".join(subject.split())[:255], "Charset": "UTF-8"},
                "Body": {
                    "Text": {"Data": _email_text(subject, message, details), "Charset": "UTF-8"},
                    "Html": {"Data": _email_html(subject, message, details), "Charset": "UTF-8"},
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


def send(dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message, details=None):
    """Send SNS and optional SES once each; failed channels remain retryable.

    ``details`` is an optional list of (label, value) pairs shown as a table in the email.
    SNS always receives the plain ``message`` text.
    """
    if recipient not in TOPICS:
        raise ValueError(f"Unsupported notification recipient: {recipient}")

    table = config.table(LOG_TABLE)
    sns_sent = False
    if _claim(table, dispatch_key, entity_id, event_type, recipient, CHANNEL_SNS):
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
        table, dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message, details
    )
    if not sns_sent and not email_sent:
        logs.info("notification already sent", dispatchKey=dispatch_key)
    return sns_sent or email_sent
