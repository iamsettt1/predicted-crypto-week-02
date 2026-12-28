#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-week-02.

Offline and deterministic: validates the bound PREDICTED.json receipt
(parses as JSON, at most 16384 bytes) and copies it to the output
directory the harness reads. No network, no secrets, stdlib only.
"""

import json
import os
import shutil
import sys
from pathlib import Path

MAX_RECEIPT_BYTES = 16384


def find_receipt() -> Path | None:
    here = Path(__file__).resolve().parent
    for candidate in (here / "PREDICTED.json", Path("/bot/PREDICTED.json")):
        if candidate.is_file():
            return candidate
    return None


def validate_receipt(receipt: Path) -> str | None:
    """Return an error message if the receipt is unusable, else None.

    Catches a truncated or oversized receipt here, with a clear message,
    instead of letting the harness reject an opaque copied file.
    """
    try:
        raw = receipt.read_bytes()
    except OSError as exc:
        return f"cannot read {receipt}: {exc}"
    if len(raw) > MAX_RECEIPT_BYTES:
        return (f"{receipt} is {len(raw)} bytes, "
                f"over the {MAX_RECEIPT_BYTES}-byte limit")
    try:
        json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"{receipt} is not valid JSON: {exc}"
    return None


def output_dir() -> Path:
    sandbox_out = Path("/output")
    if sandbox_out.is_dir():
        return sandbox_out
    local_out = Path.cwd() / "output"
    local_out.mkdir(parents=True, exist_ok=True)
    return local_out


def main() -> int:
    receipt = find_receipt()
    if receipt is None:
        print("PREDICTED.json not found beside main.py or at /bot/PREDICTED.json",
              file=sys.stderr)
        return 1
    error = validate_receipt(receipt)
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    dest = output_dir() / "PREDICTED.json"
    if receipt.resolve() != dest.resolve():
        # Copy via a temp sibling + atomic rename so the harness can
        # never observe a half-written receipt.
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(receipt, tmp)
        # Flush to disk before the rename so a crash cannot leave a
        # renamed-but-empty receipt behind.
        with open(tmp, "rb+") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    print(f"copied {receipt} -> {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
