"""Scheduler wiring. Single AsyncIOScheduler shared by the FastAPI app."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.agents import run_all_agents
from app.config import TIMEFRAMES, get_settings
from app.data import OHLCVRepository
from app.exchange.symbol_source import get_symbols
from app.llm import LLMReasoner
from app.logging_setup import get_logger
from app.regime import run_learning_cycle
from app.storage import storage
from app.storage.db import LIVE_BUY_RECONCILIATION_LOCK
from app.trading.autopilot import autopilot
from app.trading.fill_reconcile import reconcile_fills
from app.trading.performance_analytics import run_and_log_snapshot
from app.trading.reconcile import reconcile_positions
from app.trading.portfolio import portfolio_snapshot

log = get_logger(__name__)

_LLM_KV_KEY = "llm_signals"
_LLM_META_KEY = "llm_meta"


async def refresh_market_data() -> None:
    repo = OHLCVRepository()
    symbols = await get_symbols()
    for symbol in symbols:
        for tf in TIMEFRAMES:
            try:
                await repo.get(symbol, tf, refresh=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("refresh failed %s/%s: %s", symbol, tf.value, exc)


async def autopilot_tick() -> None:
    """Run agents and execute signals only when the user has hit Start."""
    await autopilot.tick(source="scheduled")


async def equity_snapshot() -> None:
    """Record current portfolio total. Runs whether autopilot is running or not."""
    mode = autopilot.state.mode
    try:
        snap = await portfolio_snapshot(mode=mode)
    except Exception as exc:  # noqa: BLE001
        log.warning("equity snapshot failed: %s", exc)
        return
    total = float(snap["total_usdt"])
    cash = float(snap["usdt_cash"])
    invested = total - cash
    storage.record_equity_snapshot(
        mode=mode, total_usdt=total, cash_usdt=cash, invested_usdt=invested,
    )


async def llm_signal_pass() -> None:
    """Hourly LLM-only pass. Off the order-placement hot path.

    Runs `run_all_agents(use_llm=True)` and stashes the aggregated signals in
    the KV store so the dashboard can show what the LLM is currently saying.
    The autopilot tick continues to run on the rule-based agents only — by
    design — but operators can read this card to sanity-check.
    """
    s = get_settings()
    if (s.llm_provider or "none").lower() == "none":
        return
    reasoner = LLMReasoner()
    if not reasoner.enabled:
        log.info("LLM disabled (no key for provider=%s); skipping LLM pass", reasoner.provider)
        return
    try:
        signals = await run_all_agents(use_llm=True)
    except Exception as exc:  # noqa: BLE001
        log.exception("llm pass failed: %s", exc)
        storage.kv_set(_LLM_META_KEY, {
            "provider": reasoner.provider,
            "last_run": datetime.now(timezone.utc).isoformat(),
            "last_error": str(exc),
            "count": 0,
        })
        return
    payload = {
        sym: {
            "action": sig.action.value,
            "confidence": sig.confidence,
            "rationale": sig.rationale,
            "agents": list(sig.contributing_agents),
        }
        for sym, sig in signals.items()
    }
    storage.kv_set(_LLM_KV_KEY, payload)
    storage.kv_set(_LLM_META_KEY, {
        "provider": reasoner.provider,
        "last_run": datetime.now(timezone.utc).isoformat(),
        "last_error": "",
        "count": len(payload),
    })
    log.info("llm pass complete: provider=%s symbols=%d", reasoner.provider, len(payload))


async def ml_learning_pass() -> None:
    """Label matured signals and periodically retrain the quality model."""
    s = get_settings()
    if not s.ml_learning_enabled:
        return
    try:
        result = await run_learning_cycle()
    except Exception as exc:  # noqa: BLE001
        log.exception("ml learning pass failed: %s", exc)
        return
    log.info("ml learning pass: %s", result)


async def reconcile_portfolio() -> None:
    """Reconcile stored positions with actual balances every 5 minutes."""
    mode = autopilot.state.mode
    try:
        result = await reconcile_positions(mode=mode)
        log.info("portfolio reconcile mode=%s result=%s", mode, result)
    except Exception as e:  # noqa: BLE001
        # Log and return — this is a scheduled job that reruns every 5 minutes;
        # re-raising just duplicates the traceback in apscheduler's executor
        # log without adding any recovery, and one failed cycle shouldn't be
        # treated as fatal for a self-healing background reconciliation job.
        log.exception("portfolio reconcile failed mode=%s: %s", mode, e)


async def reconcile_order_fills() -> None:
    """Verify live order outcomes without racing submission or position reconciliation."""
    mode = autopilot.state.mode
    if mode != "live":
        return
    owner = f"{os.getpid()}-fill-reconcile-{uuid.uuid4().hex}"
    try:
        acquired = storage.try_acquire_lock(
            LIVE_BUY_RECONCILIATION_LOCK, ttl_seconds=300.0, owner=owner
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("fill reconciliation lock unavailable: %s", exc)
        return
    if not acquired:
        log.info("fill reconciliation skipped; live BUY or portfolio reconciliation is active")
        return
    try:
        result = await reconcile_fills(mode=mode, limit=20, orders_lookback=None)
        log.info("fill reconciliation mode=%s result=%s", mode, result)
    except Exception as exc:  # noqa: BLE001
        log.exception("fill reconciliation job failed: %s", exc)
    finally:
        try:
            storage.release_lock(LIVE_BUY_RECONCILIATION_LOCK, owner=owner)
        except Exception as exc:  # noqa: BLE001
            log.exception("fill reconciliation lock release failed: %s", exc)


async def performance_analytics_pass() -> None:
    """Refresh profitability analytics snapshots for dashboards and tuning."""
    mode = autopilot.state.mode
    try:
        run_and_log_snapshot(mode=mode, lookback_days=180)
    except Exception as exc:  # noqa: BLE001
        log.exception("performance analytics pass failed mode=%s: %s", mode, exc)


def build_scheduler() -> AsyncIOScheduler:
    from app.scheduler.scheduler import build_scheduler as canonical_builder

    return canonical_builder()

