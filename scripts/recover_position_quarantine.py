"""Operator-attested recovery of a live managed-position quarantine."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.config import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--confirm", default="")
    args = parser.parse_args()

    settings = get_settings()
    if settings.ledger_mode != "live" or not settings.trading_database_path.is_file():
        parser.error("an existing live trading database is required")
    from app.storage import storage

    if args.evidence is None:
        snapshot = storage.managed_position_recovery_snapshot(args.symbol)
        print(json.dumps({"database": str(settings.trading_database_path), **snapshot}, indent=2))
        return 0
    if args.confirm != "RECOVER VERIFIED POSITION":
        parser.error("recovery requires --confirm 'RECOVER VERIFIED POSITION'")
    evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
    event_id = storage.recover_managed_position(args.symbol, evidence)
    print(f"Recorded recovery {event_id} for {args.symbol.upper()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
