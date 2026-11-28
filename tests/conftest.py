
"""Shared test setup for the MediSlot Lambda packages."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAMBDA_ROOT = ROOT / "lambda"
SHARED = LAMBDA_ROOT / "shared"

# Add the Lambda root so individual Lambda folders can be imported as packages.
for path in (LAMBDA_ROOT, SHARED):
    path_string = str(path)
    if path_string not in sys.path:
        sys.path.insert(0, path_string)

# Use local test credentials and the project's AWS region.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
