# MediSlot notifications (EventBridge -> SQS -> Lambda -> SNS + SES)

## Delivery architecture

1. Domain Lambdas publish booking, cancellation, reschedule, waitlist and blackout events to the MediSlot EventBridge bus.
2. An EventBridge rule sends every MediSlot domain event to the encrypted notification SQS queue.
3. The Notification Lambda consumes the queue. Messages that repeatedly fail move to the notification dead-letter queue.
4. The Lambda resolves the registered user email from RDS and publishes to the patient/doctor SNS topic.
5. The Lambda also sends an individual transactional email through Amazon SES. SNS and SES have separate idempotency keys, so a retry of a failed channel does not duplicate a successful channel.

The SQS queue buffers bursts and protects events while the Notification Lambda is unavailable. The queue and dead-letter queue are created by `infrastructure/app-stack.yaml`; the notification Lambda polls the queue. The Lambda event source mapping polls SQS through the AWS-managed integration; the VPC does not need an SQS interface endpoint.

## SES production sending (no sandbox)

MediSlot is configured to use SES for real recipient addresses. SES sandbox restrictions are an AWS account/region setting and cannot be disabled by application code or CloudFormation.

Before sending to unverified patient and doctor addresses, request **production access** for Amazon SES in **US East (N. Virginia), us-east-1**:

1. Open Amazon SES in `us-east-1`.
2. Verify the domain or sender email identity used by MediSlot. Configure the domain's DKIM records and any recommended SPF/DMARC records.
3. In SES Account dashboard, request production access / move out of the sandbox. Select the transactional email use case and describe booking, cancellation, rescheduling and blackout notifications. Do not test with real patients until AWS approves production sending.
4. Set GitHub repository variable `SES_FROM_EMAIL` to the verified sender address. The existing deployment workflow passes it to the App stack.
5. Deploy through GitHub Actions after CI passes.

Production access must show as approved in SES. Merely verifying the sender does not remove sandbox recipient restrictions.

## Events covered

- `AppointmentBooked`: patient and doctor.
- `AppointmentCancelled`: patient and doctor, with refund details where supplied.
- `AppointmentRescheduled`: patient and doctor.
- `DoctorBlackoutCreated`: every retained appointment's patient and the doctor.
- Waitlist offer issued/expired: patient.
- Reminder jobs use the shared SNS + SES dispatcher.

## Verification

Automated tests mock AWS services; they verify message construction, idempotency, SNS calls and SES API calls but cannot prove inbox delivery. After SES production access is approved and the deployment succeeds:

1. Book a test appointment and verify both patient and doctor receive the email.
2. Cancel a test appointment and verify both recipients receive the cancellation email.
3. Reschedule a test appointment and verify both recipients receive the new time.
4. Create a blackout with **Keep booked appointments** and verify each retained patient and the doctor receive the blackout email.
5. Also test **Cancel booked appointments**; this must use the existing cancellation/refund workflow and its cancellation notifications.

Check CloudWatch log groups `/aws/lambda/medislot-dev-notification` and `/aws/lambda/medislot-dev-reminder`, plus the SQS queue's visible-message and DLQ metrics. `SES email accepted` means SES accepted the API request, not guaranteed inbox delivery; inspect bounce/complaint events and spam folders as well.
