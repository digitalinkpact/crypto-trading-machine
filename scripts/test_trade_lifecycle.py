#!/usr/bin/env python3
"""Disabled legacy lifecycle diagnostic.

Use isolated tests with a fake exchange and temporary storage instead.
"""
from __future__ import annotations

import sys


def main() -> int:
    print(
        "Disabled: this script could modify shared paper state and access "
        "public market data. Use isolated tests with a fake exchange.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
