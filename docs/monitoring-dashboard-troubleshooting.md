# MediSlot monitoring dashboard and EventBridge checks

## EventBridge rule location

MediSlot publishes domain events to the custom event bus `medislot-<environment>-events`.
The rules `medislot-<environment>-notification` and
`medislot-<environment>-waitlist-processor` are created by
`infrastructure/app-stack.yaml` on that custom bus.

In the EventBridge console, open **Event buses**, select
`medislot-dev-events` (or the matching environment), and then open its **Rules**
tab. The Classic event routing page may initially show the `default` bus. An
error saying the waitlist rule does not exist on `EventBus default` does not
prove the rule is missing from the MediSlot custom bus.

## Dashboard metrics

The EventBridge delivery widget must query both dimensions used by the custom
bus metrics: `RuleName` and `EventBusName`. The monitoring template now includes
both dimensions for the notification and waitlist processor rules.

A metric can still show no datapoints when the selected time range contains no
matching invocations. A WAITING record in the DynamoDB waitlist table does not
by itself invoke the waitlist processor: the processor is triggered by a
`SlotSeatFreed` event.

## Dashboard log widget

The Recent application errors log widget has intentionally been removed from the operations dashboard. Application logs remain available in CloudWatch Logs under the individual Lambda log groups.

## Deploying the template change

The dashboard is managed by `infrastructure/monitoring-stack.yaml`, not by
manual edits in the CloudWatch dashboard editor. Commit and push the updated
source to the configured deployment branch (or run the existing workflow for
the target environment). The `deploy-monitoring` job deploys this stack after
the API stack and retrieves the API ID from the API stack output.
