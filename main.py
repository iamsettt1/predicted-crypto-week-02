#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-week-02.

Offline and deterministic: copies the bound PREDICTED.json receipt to the
output directory the harness reads. No network, no secrets, stdlib only.
"""

import os
import shutil
import sys
from pathlib import Path


def find_receipt() -> Path | None:
    here = Path(__file__).resolve().parent
    for candidate in (here / "PREDICTED.json", Path("/bot/PREDICTED.json")):
        if candidate.is_file():
            return candidate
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
    dest = output_dir() / "PREDICTED.json"
    if receipt.resolve() != dest.resolve():
        # Copy via a temp sibling + atomic rename so the harness can
        # never observe a half-written receipt.
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(receipt, tmp)
        os.replace(tmp, dest)
    print(f"copied {receipt} -> {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
