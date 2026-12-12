"""Operator only. One ticket per approved $25 settlement. No simulator access."""

import argparse
import hashlib
import os
import secrets
from pathlib import Path

from .intel import PRICE, blob


def issue(receipt, path):
    ref = hashlib.sha256(receipt.encode()).hexdigest()
    secret = secrets.token_hex(32)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as file:
        file.write(f"{ref}.{secret}")
    res = blob("credits", ref, {"hash": hashlib.sha256(secret.encode()).hexdigest()})
    if res.status_code != 201:
        raise RuntimeError(
            f"Ticket unconfirmed ({res.status_code}). Do not deliver. Reconcile receipt first."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-settlement", required=True)
    parser.add_argument("--paid-usd", type=float, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.paid_usd != PRICE or not args.approved_settlement.strip():
        parser.error(f"Expected one approved ${PRICE} receipt")
    issue(args.approved_settlement.strip(), args.output)
