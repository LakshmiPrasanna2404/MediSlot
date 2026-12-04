# MediSlot email notifications (Amazon SES)

## What this update enables

- Appointment booking: patient and doctor receive email.
- Patient cancellation: patient and doctor receive email.
- Doctor cancellation / slot cancellation: affected patient receives email with the cancellation reason and refund details.
- Rescheduling: patient and doctor receive email after the reschedule saga succeeds.
- Blackout with **Keep booked appointments**: each affected patient receives confirmation that the existing appointment remains confirmed; the doctor receives a blackout summary.
- Blackout with **Cancel booked appointments**: the existing slot-cancellation workflow sends cancellation/refund emails to affected patients; the doctor receives the blackout summary.
- Existing waitlist offer and reminder notifications are also delivered by email.

SNS topic publishing remains enabled. SNS and SES have independent dispatch-log keys, so a retry after one channel fails does not duplicate a successful send through the other channel.

## Required SES setup in us-east-1

1. Open Amazon SES in **US East (N. Virginia), us-east-1**.
2. Create and verify the sender email identity you intend to use (for example, a mailbox you control). Complete the verification message sent by SES.
3. Request and obtain SES production access in us-east-1. The deployment workflow deliberately stops if `ProductionAccessEnabled` is not `true`; it will not silently deploy an email configuration that can only send to sandbox-verified recipients.
4. In GitHub, open the MediSlot repository Settings → Secrets and variables → Actions → Variables. Add a repository **variable** named `SES_FROM_EMAIL` and set it to the exact verified sender address from step 2. This is an address, not a password or secret.
5. Push this project update and run the existing deployment workflow. The workflow passes this value to both the App and Jobs CloudFormation stacks and checks SES production access before deploying the scheduled jobs.

The network stack now creates an SES API interface VPC endpoint. MediSlot Lambda functions run in private subnets and the existing VPC has no NAT gateway, so the endpoint is required for private SES API access. It is deployed by the existing Network Stack job.

## End-to-end verification

After the workflow completes successfully, use real test patient and doctor accounts whose email addresses are verified in SES (while the SES account is in sandbox):

1. **Booking:** book an available slot. Confirm a booking email arrives at both patient and doctor addresses.
2. **Patient cancellation:** cancel a confirmed appointment. Confirm cancellation emails arrive at the patient and doctor addresses.
3. **Doctor cancellation:** cancel a booked slot from the doctor dashboard. Confirm the patient receives cancellation and refund details.
4. **Reschedule:** move a confirmed appointment to another available slot. Confirm both patient and doctor receive the new appointment time.
5. **Completion:** mark a started appointment COMPLETED from the doctor schedule. Confirm both patient and doctor receive an email.\n6. **No-show:** allow a test appointment to pass its end time plus the configured 30-minute grace period (or mark it NO_SHOW from the doctor schedule). Confirm both patient and doctor receive an email. The automatic job continues to mark still-CONFIRMED appointments NO_SHOW after 30 minutes.\n7. **Blackout / Keep:** create a blackout on a date with confirmed appointments and choose Keep. Confirm each affected patient receives a message that the appointment remains confirmed and the doctor receives the blackout summary.
8. **Blackout / Cancel:** create a blackout on a date with confirmed appointments and choose Cancel. Confirm patients receive cancellation/refund emails and the doctor receives the blackout summary.

Check `/aws/lambda/medislot-dev-notification` and `/aws/lambda/medislot-dev-reminder` in CloudWatch. Successful sends log `SES email sent`; failures log `SES email delivery failed` with the AWS error. A successful SES API response means SES accepted the message, not that it reached the inbox; also check inbox, spam, bounces and complaints.

## Important limits

This repository update does not verify an SES identity, move an SES account out of the sandbox, or send a live email by itself. Those are account-level SES prerequisites. The automated tests in this update mock the SES/SNS clients; final live-delivery verification must be performed in the deployed AWS account using the end-to-end steps above.
