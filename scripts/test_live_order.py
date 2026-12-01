#!/usr/bin/env python3
"""Disabled legacy live-order diagnostic.

Use isolated tests with a fake exchange. This script must never submit orders.
"""
from __future__ import annotations

import sys


def main() -> int:
    print(
        "Disabled: this script cannot access an exchange or submit orders. "
        "Use isolated tests with a fake exchange.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
