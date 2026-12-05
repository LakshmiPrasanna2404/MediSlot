#!/usr/bin/env python3
"""Fail deployment unless the configured SES sender can send in this region.

Accepts either a verified email identity or a verified parent domain identity.
The SES account must have production access so transactional emails can reach
unverified customer addresses.
"""

import os
import sys

import boto3


def main() -> int:
    region = os.environ.get("AWS_REGION", "").strip()
    sender = os.environ.get("SES_FROM_EMAIL", "").strip()
    if not region:
        print("::error::AWS_REGION is not configured")
        return 1
    if not sender or "@" not in sender:
        print("::error::Repository variable SES_FROM_EMAIL must contain the verified sender address")
        return 1

    ses = boto3.client("sesv2", region_name=region)
    account = ses.get_account()
    if not account.get("ProductionAccessEnabled", False):
        print(
            f"::error::Amazon SES in {region} is still in the sandbox. "
            "Request and obtain production access before deploying MediSlot email notifications."
        )
        return 1

    identities = []
    paginator = ses.get_paginator("list_email_identities")
    for page in paginator.paginate():
        identities.extend(page.get("EmailIdentities", []))

    domain = sender.rsplit("@", 1)[1].lower()
    candidates = [
        item for item in identities
        if item.get("IdentityName", "").lower() in {sender.lower(), domain}
    ]
    if not candidates:
        print(
            f"::error::SES sender {sender} is not a verified email or domain identity in {region}. "
            "Verify the sender (or its domain) in Amazon SES."
        )
        return 1

    verified = False
    for item in candidates:
        identity = item["IdentityName"]
        details = ses.get_email_identity(EmailIdentity=identity)
        if (
            details.get("VerificationStatus") == "SUCCESS"
            and details.get("VerifiedForSendingStatus", False)
        ):
            verified = True
            break

    if not verified:
        print(
            f"::error::SES identity for {sender} is not verified for sending in {region}. "
            "Complete identity verification before deployment."
        )
        return 1

    print(
        f"SES pre-deployment check passed in {region}: production access is enabled and "
        f"{sender} is covered by a verified sending identity."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
