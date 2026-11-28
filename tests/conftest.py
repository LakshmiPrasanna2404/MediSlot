"""Shared test setup for the MediSlot Lambda packages."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "lambda" / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

# Lambdas are deployed as separate packages; tests add their source roots explicitly.
for package in ("booking", "reschedule_starter", "waitlist_processor"):
    package_path = ROOT / "lambda" / package
    if str(package_path) not in sys.path:
        sys.path.insert(0, str(package_path))

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
