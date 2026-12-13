# MediSlot individual email notifications (SNS only)

MediSlot sends appointment and reminder emails through Amazon SNS. Each registered user has a dedicated SNS topic named `medislot-{environment}-user-{user_id}`. The notification dispatcher looks up that user's email address in the RDS `users` table and ensures that address is subscribed only to that user's topic.

## First notification and confirmation

1. When a user registers, MediSlot creates their individual SNS topic and subscribes their registered email address. Existing accounts are provisioned lazily the first time a notification is sent.
2. SNS sends its standard subscription confirmation email to that address.
3. The user must open that email and choose **Confirm subscription**.
4. After confirmation, only notifications published to that user's topic are delivered to that email address.

A user must confirm the subscription before email delivery starts. If a notification is published before confirmation, it is not delivered to the inbox; subsequent notifications are delivered after confirmation.

## Deployment

1. Commit and push the updated project files.
2. Run the existing GitHub Actions deployment workflow for the intended environment. It deploys the updated Events, IAM, App and Jobs stacks and rebuilds the Lambda packages.
3. No `NOTIFICATION_EMAIL`, `SES_FROM_EMAIL`, SES identity, SES production access, or manual AWS resource creation is required.
4. The IAM roles permit topic creation only for MediSlot topics carrying the project and environment tags, and permit subscription/publication only to the per-user topic name prefix.

## Verification

1. Trigger a notification for Patient A. Confirm the SNS subscription email sent to Patient A and click **Confirm subscription**.
2. Trigger another notification for Patient A and verify it arrives only at Patient A's email.
3. Trigger a notification for Patient B, confirm Patient B's subscription, and verify it arrives only at Patient B's email.
4. Repeat for a doctor account.
5. Check `/aws/lambda/medislot-dev-notification` and `/aws/lambda/medislot-dev-reminder` for `individual SNS email subscription ensured` and `SNS notification published` log entries.

The old shared patient and doctor SNS topics are retained as legacy resources for stack compatibility, but this code no longer publishes to them and the shared Gmail subscriptions are removed by the Events stack update.
