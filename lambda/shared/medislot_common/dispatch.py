"""Exactly-once notification dispatch (DynamoDB dispatch-log + SNS).

Every notification has a dispatch key, <entityId>#<event or interval>#<recipient>,
for example <appointmentId>#reminder-24h#patient. Before publishing to SNS the
key is written to the dispatch-log table with attribute_not_exists, so of any
number of runs (EventBridge retries, a duplicate event, a job run twice, the
one-time schedule plus the sweeper) only the first one sends. If SNS refuses
the message the key is deleted again and the error is raised, so the retry
sends it.

SNS topics: one per recipient type (patient, doctor). Real e-mail delivery is
out of scope; messages are published and verified on the topic. The recipient's
user id, role and the event type travel as message attributes.
"""

import os
import time

from botocore.exceptions import ClientError

from . import config, logs

LOG_TABLE = "DISPATCH_LOG_TABLE"
TOPICS = {"patient": "PATIENT_TOPIC_ARN", "doctor": "DOCTOR_TOPIC_ARN"}


def key(entity_id, what, recipient):
    return f"{entity_id}#{what}#{recipient}"


def send(dispatch_key, entity_id, event_type, recipient, recipient_user_id, subject, message):
    """Publish one notification once. Returns True if sent now, False if it had been sent before."""
    table = config.table(LOG_TABLE)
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
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            logs.info("notification already sent", dispatchKey=dispatch_key)
            return False
        raise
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
        # Not sent: free the key so the retry can send it.
        table.delete_item(Key={"dispatchKey": dispatch_key})
        logs.metric("NotificationFailures", EventType=event_type)
        raise
    logs.metric("NotificationsDispatched", EventType=event_type, Recipient=recipient)
    logs.info("notification sent", dispatchKey=dispatch_key, eventType=event_type, recipient=recipient)
    return True
