"""Idempotent notification dispatch to SNS and registered-user email via SES.

SNS and email have independent dispatch-log keys. This matters when one channel
succeeds and the other fails: a retry only repeats the channel that failed.
"""

import os
import time

from botocore.exceptions import ClientError

from . import config, db, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
TOPICS = {"patient": "PATIENT_TOPIC_ARN", "doctor": "DOCTOR_TOPIC_ARN"}


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def _claim(table, dispatch_key, entity_id, event_type, recipient):
    try:
        table.put_item(
            Item={
                "dispatchKey": dispatch_key,
                "entityId": entity_id,
                "eventType": event_type,
                "recipient": recipient,
                "createdAt": int(time.time()),
            },
            ConditionExpression="attribute_not_exists(dispatchKey)",
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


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
                "Body": {"Text": {"Data": message, "Charset": "UTF-8"}},
            },
        )
    except Exception:
        table.delete_item(Key={"dispatchKey": email_key})
        logs.metric("NotificationEmailFailures")
        raise
    logs.metric("NotificationEmailsDispatched")
    logs.info("notification email accepted", dispatchKey=email_key, eventType=event_type, recipient=recipient)
    return True


def send(dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message):
    """Send SNS and, when configured, SES once each; return whether any channel sent now."""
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
        except Exception:
            table.delete_item(Key={"dispatchKey": dispatch_key})
            logs.metric("NotificationFailures")
            raise
        sns_sent = True
        logs.metric("NotificationsDispatched")
        logs.info("SNS notification published", dispatchKey=dispatch_key, eventType=event_type,
                  recipient=recipient)

    # Do not couple the SES idempotency key to SNS: a successful SNS publish
    # must not prevent a retry from completing a failed email delivery.
    email_sent = _send_email(
        table, dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message
    )
    if not sns_sent and not email_sent:
        logs.info("notification already sent", dispatchKey=dispatch_key)
    return sns_sent or email_sent
