"""Auto-pilot controller.

Single source of truth for "are we trading?". Runs in either PAPER or LIVE mode
based on `settings.paper_trading`. Both modes share the SQLite store, so the
agent-attribution stats earned during paper trading carry straight into live.

Each tick:
  1. Run risk gates over all open positions (stop-loss / take-profit / trailing /
     max-hold). Force-exit anything that hit a rule.
  2. Check drawdown circuit breaker. If tripped, skip new BUYs.
  3. Run agents → aggregator → execute high-confidence signals subject to
     cooldown, max_open_positions, max_long_exposure, volatility-scaled sizing.
"""
from __future__ import annotations

import asyncio
from contextvars import Context
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from app.agents import run_all_agents
from app.config import Timeframe, get_settings
from app.exchange import BinanceUSClient, Order, OrderSide, OrderStatus, OrderType
from app.exchange.client import InvalidOrderResponse
from app.exchange.derivatives import derivatives
from app.exchange.filters import filters
from app.exchange.orderbook import liquidity_gate
from app.exchange.ws_stream import live_prices
from app.exchange.telemetry import exchange_telemetry
from app.financial import (
    balance_map, exchange_asset_balance, exchange_balance_maps, financial_decimal,
    live_position_values, validate_live_snapshot,
)
from app.logging_setup import get_logger
from app.regime import online_regime
from app.signals import EntryStatus, SignalAction
from app.storage import storage
from app.storage.db import (
    LIVE_BUY_RECONCILIATION_LOCK,
    managed_position_lock_name,
)
from app.trading.audit import trade_audit_logger
from app.trading import risk
from app.trading.paper import paper_exchange
from app.trading.portfolio import portfolio_snapshot
from app.trading.risk_manager import RiskManager
from app.trading.execution_context import (
    PositionGuard, position_guards, position_is_quarantined, quarantine_position,
)

log = get_logger(__name__)

_STATE_KEY = "autopilot_state"
_SKIP_STATS_KEY = "autopilot_skip_stats"
_LAST_TICK_DEBUG_KEY = "autopilot_last_tick_debug"
_ML_GATE_STATS_KEY = "ml_gate_stats"
_DRAWDOWN_HALT_KEY = "drawdown_halt"
_BASELINE_HALT_KEY = "baseline_unavailable"
_CIRCUIT_BREAKER_FAILURE_KEY = "circuit_breaker_check_failed"
_FILTERS_HALT_KEY = "exchange_filters_unavailable"
_ML_GATE_HALT_KEY = "ml_gate_unavailable"
LAST_COMPLETED_TICK_KEY = "autopilot_last_completed_tick"
MANAGED_LIQUIDATION_CONFIRMATION = "LIQUIDATE MANAGED POSITIONS"


def _net_buy_position_qty(
    symbol: str,
    filled_qty: Decimal,
    commission: Optional[Decimal],
    commission_asset: Optional[str],
    raw_fills: Optional[list[dict]] = None,
) -> Decimal:
    """Return sellable base quantity after a buy fee charged in the base asset."""
    base_asset = symbol.upper().removesuffix("USDT")
    base_commission = Decimal("0")
    if raw_fills is not None:
        for fill in raw_fills:
            if str(fill.get("commissionAsset", "")).upper() != base_asset:
                continue
            try:
                base_commission += Decimal(str(fill["commission"]))
            except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError("invalid base-asset commission in buy fills") from exc
    elif commission is not None and commission_asset is not None and commission_asset.upper() == base_asset:
        base_commission = commission
    if base_commission < 0:
        raise ValueError("buy commission cannot be negative")
    if base_commission == 0:
        return filled_qty
    net_qty = filled_qty - base_commission
    if net_qty <= 0:
        raise ValueError("base-asset buy commission consumes the entire fill")
    return net_qty


# Exit reasons that sell only a fraction of the position (the TP scale-out
# ladder). Every other reason is a full exit that flattens the free balance.
_PARTIAL_EXIT_REASONS = frozenset({"take_profit_1", "take_profit_2"})


# A MARKET order can end EXPIRED/CANCELED after executing part of its quantity
# (thin book). Those coins really moved, so they must be booked at the executed
# quantity; ignoring them leaves an untracked, unprotected holding.
_EXECUTED_STATUSES = (
    OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED, OrderStatus.EXPIRED, OrderStatus.CANCELED,
)


@dataclass
class AutopilotState:
    running: bool = False
    mode: str = "paper"  # "paper" | "live"
    started_at: Optional[datetime] = None
    last_tick_at: Optional[datetime] = None
    last_action: str = ""
    last_error: str = ""
    trades_executed: int = 0
    starting_balance_usdt: Optional[Decimal] = None
    cooldowns: dict[str, str] = field(default_factory=dict)  # symbol -> iso ts

    def to_dict(self) -> dict:
        return {
            "running": self.running,
            "mode": self.mode,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_action": self.last_action,
            "last_error": self.last_error,
            "trades_executed": self.trades_executed,
            "starting_balance_usdt": (
                str(self.starting_balance_usdt) if self.starting_balance_usdt else None
            ),
            "cooldowns": self.cooldowns,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "AutopilotState":
        s = cls()
        s.running = bool(d.get("running"))
        s.mode = d.get("mode") or "paper"
        s.started_at = _parse_dt(d.get("started_at"))
        s.last_tick_at = _parse_dt(d.get("last_tick_at"))
        s.last_action = d.get("last_action") or ""
        s.last_error = d.get("last_error") or ""
        s.trades_executed = int(d.get("trades_executed") or 0)
        sb = d.get("starting_balance_usdt")
        s.starting_balance_usdt = Decimal(sb) if sb else None
        s.cooldowns = dict(d.get("cooldowns") or {})
        return s


def _parse_dt(v: Optional[str]) -> Optional[datetime]:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None


def _model_age_hours(trained_at: Optional[str]) -> Optional[float]:
    """Age in hours of a model artifact from its ISO ``trained_at`` stamp.

    Returns None if the timestamp is missing or unparseable (caller then treats
    the model as fresh — staleness can only relax, never tighten, the gate).
    """
    dt = _parse_dt(trained_at)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _agent_names(value) -> set[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return set()
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(agent) for agent in value}


def _has_profitstream_buy_order(
    order_history: list[dict], symbol: str, entry_ts: str | None,
) -> bool:
    position_entry = _parse_dt(entry_ts)
    if position_entry is None:
        return False
    if position_entry.tzinfo is None:
        position_entry = position_entry.replace(tzinfo=timezone.utc)
    for order in order_history:
        if (
            order.get("mode") != "live"
            or order.get("symbol") != symbol
            or order.get("side") != "BUY"
            or order.get("status") not in {"FILLED", "PARTIALLY_FILLED", "EXPIRED", "CANCELED"}
            or "profitstream_strategy" not in _agent_names(order.get("agents"))
        ):
            continue
        try:
            order_time = _parse_dt(order.get("ts"))
            if order_time is None:
                continue
            if order_time.tzinfo is None:
                order_time = order_time.replace(tzinfo=timezone.utc)
            if (
                Decimal(str(order.get("filled_qty") or 0)) > 0
                and abs((order_time - position_entry).total_seconds()) <= 5
            ):
                return True
        except (InvalidOperation, TypeError, ValueError):
            continue
    return False


def _active_revision() -> str:
    configured = os.getenv("GIT_REVISION")
    if configured:
        return configured
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class Autopilot:
    """Singleton trading controller."""

    def __init__(self) -> None:
        # Restore persisted state across restarts.
        saved = storage.kv_get(_STATE_KEY) or {}
        self.state = AutopilotState.from_dict(saved) if saved else AutopilotState()
        # Always sync mode with current settings on boot.
        self.state.mode = "paper" if get_settings().paper_trading else "live"
        self._lock = asyncio.Lock()
        # Per-process identity for the cross-process tick mutex. Two app
        # instances sharing the SQLite DB get different owners, so only one can
        # hold the lock and execute a tick at a time.
        self._owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        # Last ML-gate model version we logged (avoids per-tick log spam).
        self._ml_logged_version: Optional[int] = None
        # Cached BTC market-regime verdict: (allowed, reason, monotonic_ts).
        # The regime is portfolio-wide, so it is computed once and reused for
        # every symbol within a tick instead of refetching BTC per candidate.
        self._market_regime_cache: Optional[tuple[bool, str, float]] = None
        # Scored BTC regime (-2..+2) from the most recent _market_gate() call.
        # Defaults to "bull" (2) so unit tests that mock _market_gate wholesale
        # never trip the sideways-tier stricter-score check below by accident;
        # real ticks always overwrite this before it's read.
        self._last_regime_score: int = 2
        self._orderbook_retry_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._initial_tick_task: Optional[asyncio.Task] = None

    # ── persistence ────────────────────────────────────────────────────
    def _save(self) -> None:
        storage.kv_set(_STATE_KEY, self.state.to_dict())

    def _set_entry_safety_halt(self, key: str, reason: str) -> None:
        storage.kv_set(key, {
            "active": True,
            "reason": reason,
            "since": datetime.now(timezone.utc).isoformat(),
        })

    def _clear_entry_safety_halt(self, key: str) -> None:
        existing = storage.kv_get(key) or {}
        if isinstance(existing, dict) and existing.get("active"):
            existing["active"] = False
            existing["cleared_at"] = datetime.now(timezone.utc).isoformat()
            storage.kv_set(key, existing)

    def _entry_block_reason(self) -> Optional[str]:
        """Return a human-readable reason if new BUY entries must be blocked."""
        if self.state.starting_balance_usdt is None:
            return "baseline_unavailable: no valid starting portfolio equity"
        for key, name in (
            (_BASELINE_HALT_KEY, "baseline_unavailable"),
            (_CIRCUIT_BREAKER_FAILURE_KEY, "circuit_breaker_check_failed"),
            (_FILTERS_HALT_KEY, "exchange_filters_unavailable"),
            (_ML_GATE_HALT_KEY, "ml_gate_unavailable"),
        ):
            state = storage.kv_get(key) or {}
            if isinstance(state, dict) and state.get("active"):
                return f"{name}: {state.get('reason') or 'safety dependency unavailable'}"
        if not getattr(get_settings(), "emergency_halt_enabled", True):
            return None
        halt = storage.kv_get("emergency_halt") or {}
        if isinstance(halt, dict) and isinstance(halt.get("active"), bool) and halt["active"]:
            level = halt.get("level") or "new_entries_blocked"
            reason = halt.get("reason") or "watchdog emergency halt"
            return f"emergency_halt:{level}:{reason}"
        tick_protection = storage.kv_get("tick_protection") or {}
        if isinstance(tick_protection, dict) and isinstance(tick_protection.get("active"), bool) and tick_protection["active"]:
            reason = tick_protection.get("reason") or "stale_tick_protection"
            return f"tick_protection:{reason}"
        return None

    # ── lifecycle ──────────────────────────────────────────────────────
    async def start(self) -> AutopilotState:
        if self.state.running:
            raise RuntimeError("Autopilot is already running; stop it before restarting")
        s = get_settings()
        self.state.mode = "paper" if s.paper_trading else "live"

        if self.state.mode == "live":
            if not (s.binance_api_key.get_secret_value()
                    and s.binance_api_secret.get_secret_value()):
                raise RuntimeError(
                    "Live trading requires Binance.US API credentials. "
                    "Save them on Settings, or switch to Paper mode."
                )
        else:
            paper_exchange.ensure_seeded()

        # Capture baseline portfolio value.
        try:
            snap = await portfolio_snapshot(mode=self.state.mode)
            if self.state.mode == "live":
                validate_live_snapshot(snap)
            self.state.starting_balance_usdt = snap["total_usdt"]
            self._clear_entry_safety_halt(_BASELINE_HALT_KEY)
        except Exception as exc:  # noqa: BLE001
            self.state.last_error = f"baseline fetch failed: {exc}"
            self._set_entry_safety_halt(_BASELINE_HALT_KEY, self.state.last_error)
            log.critical("%s; new BUY entries blocked", self.state.last_error)

        self.state.running = True
        self.state.started_at = datetime.now(timezone.utc)
        self.state.trades_executed = 0
        if self.state.starting_balance_usdt is not None:
            self.state.last_error = ""
        self.state.last_action = f"started ({self.state.mode})"
        log.warning("AUTOPILOT STARTED — mode=%s", self.state.mode)
        self._save()
        # Kick an immediate tick in the background so the user doesn't wait up
        # to 15 min for the next cron slot before any trade can fire.
        try:
            self._initial_tick_task = asyncio.create_task(
                self.tick(source="initial"), name="autopilot-initial-tick"
            )
            self._initial_tick_task.add_done_callback(self._log_initial_tick_result)
            log.info("autopilot first tick scheduled immediately after Start")
        except RuntimeError as exc:  # no running loop — extremely unlikely here
            log.warning("could not schedule immediate tick: %s", exc)
        return self.state

    @staticmethod
    def _log_initial_tick_result(task: asyncio.Task) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            log.info("autopilot initial tick cancelled")
        except Exception as exc:  # noqa: BLE001
            log.exception("autopilot initial tick failed: %s", exc)

    async def stop(self) -> AutopilotState:
        """Stop strategy ticks while leaving open positions under risk management."""
        self.state.running = False
        self.state.last_action = "stopped; open positions remain under risk management"
        self.state.last_error = ""
        log.warning("AUTOPILOT STOPPED — existing positions remain under risk management")
        self._save()
        return self.state

    async def liquidate_managed_positions(self, *, confirmation: str) -> dict:
        if confirmation != MANAGED_LIQUIDATION_CONFIRMATION or self.state.running:
            return await self._liquidate_managed_positions_locked(confirmation=confirmation)

        lock_name = "autopilot_tick"
        lock_owner = f"{self._owner}-liquidation-{uuid.uuid4().hex[:8]}"
        try:
            acquired = storage.try_acquire_lock(
                lock_name,
                ttl_seconds=max(
                    300,
                    int(getattr(get_settings(), "autopilot_tick_timeout_seconds", 50)) + 30,
                ),
                owner=lock_owner,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("managed liquidation could not acquire the autopilot tick lock")
            return self._managed_liquidation_blocked(
                f"tick lock unavailable: {type(exc).__name__}"
            )
        if not acquired:
            return self._managed_liquidation_blocked(
                "an autopilot tick is active or another process owns the tick lock"
            )

        try:
            if self._lock.locked():
                return self._managed_liquidation_blocked(
                    "an in-process autopilot tick is still active"
                )
            async with self._lock:
                return await self._liquidate_managed_positions_locked(
                    confirmation=confirmation
                )
        finally:
            storage.release_lock(lock_name, owner=lock_owner)

    def _managed_liquidation_blocked(self, reason: str) -> dict:
        self.state.last_action = f"managed liquidation blocked: {reason}"
        self.state.last_error = reason
        self._save()
        return {
            "status": "blocked",
            "liquidated": [],
            "partial_fills": [],
            "failures": [{"symbol": "ALL", "reason": reason}],
        }

    def _acquire_managed_position_guard(
        self, symbol: str, purpose: str
    ) -> tuple[bool, str, str]:
        name = managed_position_lock_name(symbol, "live")
        owner = f"{os.getpid()}-{purpose}-{uuid.uuid4().hex}"
        acquired = storage.try_acquire_lock(name, ttl_seconds=300.0, owner=owner)
        if acquired:
            guards = dict(position_guards.get() or {})
            guards[symbol.upper()] = PositionGuard(storage, name, owner)
            position_guards.set(guards)
        return acquired, name, owner

    def _release_managed_position_guard(self, name: str, owner: str) -> None:
        guards = dict(position_guards.get() or {})
        symbol = name.rsplit(":", 1)[-1]
        guard = guards.get(symbol)
        if guard is None or guard.name != name or guard.owner != owner:
            log.critical("managed-position lock ownership context missing for %s", symbol)
            return
        try:
            if isinstance(sys.exception(), asyncio.CancelledError) and not guard.quarantined:
                guard.quarantine("managed-position operation cancelled")
            if not guard.quarantined:
                storage.release_lock(name, owner=owner)
        finally:
            guards.pop(symbol, None)
            position_guards.set(guards)

    async def _liquidate_managed_positions_locked(self, *, confirmation: str) -> dict:
        """Sell only fully reconciled, ProfitStream-owned live positions."""
        report = {"status": "blocked", "liquidated": [], "partial_fills": [], "failures": []}

        def finish(status: str) -> dict:
            report["status"] = status
            self.state.last_action = (
                f"managed liquidation {status}: {len(report['liquidated'])} sold, "
                f"{len(report['failures'])} failed"
            )
            self.state.last_error = "; ".join(
                f"{item['symbol']}: {item['reason']}" for item in report["failures"]
            )
            self._save()
            return report

        if confirmation != MANAGED_LIQUIDATION_CONFIRMATION:
            report["failures"].append({"symbol": "ALL", "reason": "explicit confirmation required"})
            return report
        if self.state.running:
            report["failures"].append({"symbol": "ALL", "reason": "stop strategy ticks first"})
            return report
        settings = get_settings()
        if self.state.mode != "live" or settings.ledger_mode != "live":
            report["failures"].append({"symbol": "ALL", "reason": "live mode required"})
            return finish("failed")

        positions = [
            position for position in storage.all_positions()
            if position.get("mode") == "live"
        ]
        if not positions:
            return finish("no_managed_positions")

        try:
            await filters.load()
            if not filters.loaded:
                raise RuntimeError("exchange filters unavailable")
            client = BinanceUSClient()
            order_history = storage.recent_orders(limit=1000, mode="live")
        except Exception as exc:  # noqa: BLE001
            log.exception("managed liquidation preflight failed")
            report["failures"].append({
                "symbol": "ALL",
                "reason": f"preflight failed: {type(exc).__name__}",
            })
            return finish("failed")

        for candidate in positions:
            symbol = str(candidate.get("symbol") or "").upper()
            owner_agents = _agent_names(candidate.get("agents"))
            strategy = str(candidate.get("entry_strategy") or "").strip()
            has_profitstream_fill = _has_profitstream_buy_order(
                order_history, symbol, candidate.get("entry_ts")
            )
            if (
                not symbol.endswith("USDT")
                or "profitstream_strategy" not in owner_agents
                or not strategy
                or not has_profitstream_fill
            ):
                report["failures"].append({
                    "symbol": symbol or "UNKNOWN",
                    "reason": "ProfitStream position ownership is unverified",
                })
                log.error("managed liquidation skipped %s: position ownership is unverified", symbol)
                continue

            try:
                position_lock_acquired, position_lock_name, position_lock_owner = (
                    self._acquire_managed_position_guard(symbol, "liquidation")
                )
            except Exception as exc:  # noqa: BLE001
                report["failures"].append({
                    "symbol": symbol,
                    "reason": f"managed-position lock failed: {type(exc).__name__}",
                })
                continue
            if not position_lock_acquired:
                report["failures"].append({
                    "symbol": symbol,
                    "reason": "protective-stop or risk operation is active",
                })
                continue

            lock_name = f"order:live:{symbol}:SELL"
            lock_owner = f"{self._owner}-{uuid.uuid4().hex[:8]}"
            try:
                if not storage.try_acquire_lock(lock_name, ttl_seconds=300.0, owner=lock_owner):
                    self._release_managed_position_guard(
                        position_lock_name, owner=position_lock_owner
                    )
                    report["failures"].append({"symbol": symbol, "reason": "SELL order lock is busy"})
                    continue
            except Exception as exc:  # noqa: BLE001
                try:
                    self._release_managed_position_guard(
                        position_lock_name, owner=position_lock_owner
                    )
                except Exception:
                    log.exception("managed-position lock release failed for %s", symbol)
                report["failures"].append({
                    "symbol": symbol,
                    "reason": f"SELL order lock failed: {type(exc).__name__}",
                })
                continue

            submission_started = False
            abort_after_current = False
            try:
                position = storage.get_position(symbol, mode="live")
                if not position or position.get("mode") != "live":
                    report["failures"].append({"symbol": symbol, "reason": "managed position is missing"})
                    continue
                quantity, _entry_price = live_position_values(position)
                if (
                    quantity <= 0
                    or "profitstream_strategy" not in _agent_names(position.get("agents"))
                    or not str(position.get("entry_strategy") or "").strip()
                    or position.get("entry_ts") != candidate.get("entry_ts")
                    or not _has_profitstream_buy_order(
                        order_history, symbol, position.get("entry_ts")
                    )
                ):
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": "current position ownership or quantity is invalid",
                    })
                    continue

                unresolved = [
                    intent for intent in storage.pending_order_intents("live")
                    if intent.get("symbol") == symbol
                ]
                if unresolved:
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": "unresolved local order intent",
                    })
                    continue
                if self._stop_allowed(symbol):
                    stop_state, _stop_order = await self._protective_stop_manager().inspect(
                        symbol, str(position.get("entry_ts") or "")
                    )
                    if stop_state not in {"canceled", "absent"}:
                        if stop_state in {"ambiguous", "partial", "filled"}:
                            quarantine_position(symbol, f"protective stop state: {stop_state}")
                        report["failures"].append({
                            "symbol": symbol,
                            "reason": f"protective-stop state is {stop_state}",
                        })
                        continue

                account = await client.account()
                if not isinstance(account, dict) or not isinstance(account.get("balances"), list):
                    quarantine_position(symbol, "liquidation account balances unavailable")
                    report["failures"].append({"symbol": symbol, "reason": "account balances unavailable"})
                    continue
                if account.get("canTrade") is not True:
                    report["failures"].append({"symbol": symbol, "reason": "exchange account cannot trade"})
                    continue
                base_asset = symbol.removesuffix("USDT")
                try:
                    totals, available = exchange_balance_maps(account)
                except ValueError as exc:
                    quarantine_position(symbol, "liquidation balance invalid")
                    report["failures"].append({
                        "symbol": symbol, "reason": f"exchange balance is invalid: {exc}",
                    })
                    continue
                if base_asset not in totals:
                    quarantine_position(symbol, "liquidation balance missing or ambiguous")
                    report["failures"].append({"symbol": symbol, "reason": "exchange balance is missing or ambiguous"})
                    continue
                free = available[base_asset]
                locked = totals[base_asset] - free
                if free != quantity or locked != 0:
                    quarantine_position(symbol, "liquidation balance mismatch")
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": (
                            f"balance mismatch: managed={quantity}, free={free}, locked={locked}"
                        ),
                    })
                    continue

                open_orders = await client.open_orders(symbol)
                if not isinstance(open_orders, list):
                    quarantine_position(symbol, "liquidation open orders unavailable")
                    report["failures"].append({"symbol": symbol, "reason": "open orders unavailable"})
                    continue
                if open_orders:
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": "open exchange order exists; protective/order state preserved",
                    })
                    continue

                if not filters.is_listed(symbol):
                    report["failures"].append({"symbol": symbol, "reason": "symbol filters/listing unavailable"})
                    continue
                price = await self._price(symbol)
                sell_quantity = filters.round_qty(symbol, quantity)
                if sell_quantity <= 0 or not filters.meets_min(symbol, sell_quantity, price):
                    report["failures"].append({"symbol": symbol, "reason": "managed position is dust or below exchange minimum"})
                    continue

                submission_started = True
                order = await self._submit_locked(
                    symbol,
                    OrderSide.SELL,
                    sell_quantity,
                    ["profitstream_strategy", "exit:operator_liquidation"],
                    entry_strategy=str(position.get("entry_strategy") or ""),
                )
                filled = order.filled_quantity if order else Decimal("0")
                if (
                    order is not None
                    and filled > 0
                    and (order.status is not OrderStatus.FILLED or filled != sell_quantity)
                ):
                    report["partial_fills"].append({
                        "symbol": symbol,
                        "quantity": str(filled),
                        "client_order_id": order.client_order_id,
                        "status": order.status.value,
                    })
                if (
                    order is None
                    or order.status is not OrderStatus.FILLED
                    or filled != sell_quantity
                ):
                    quarantine_position(
                        symbol, "liquidation outcome unresolved or partial",
                        order.client_order_id if order else None,
                    )
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": (
                            "sell outcome unresolved or partial; no retry attempted "
                            f"(requested={sell_quantity}, filled={filled})"
                        ),
                    })
                    break

                updated_position = storage.get_position(symbol, mode="live")
                remaining = (
                    Decimal(str(updated_position.get("qty") or 0))
                    if updated_position else Decimal("0")
                )
                expected_remaining = quantity - filled
                # SQLite stores position quantities as REAL, so compare with a
                # tiny representation tolerance rather than rejecting float noise.
                tolerance = max(
                    Decimal("1e-12"),
                    abs(expected_remaining) * Decimal("1e-12"),
                )
                if abs(remaining - expected_remaining) > tolerance:
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": (
                            "filled sell was not reconciled to the managed position "
                            f"(expected_remaining={expected_remaining}, actual_remaining={remaining})"
                        ),
                    })
                    break
                report["liquidated"].append({
                    "symbol": symbol,
                    "quantity": str(filled),
                    "client_order_id": order.client_order_id,
                })
                if filled != quantity:
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": f"unsellable residual remains: {quantity - filled}",
                    })
            except Exception as exc:  # noqa: BLE001
                quarantine_position(symbol, f"liquidation failed: {type(exc).__name__}")
                log.exception("managed liquidation failed for %s", symbol)
                report["failures"].append({
                    "symbol": symbol,
                    "reason": f"operation failed: {type(exc).__name__}",
                })
                abort_after_current = submission_started
            finally:
                try:
                    storage.release_lock(lock_name, owner=lock_owner)
                except Exception as exc:  # noqa: BLE001
                    log.exception("managed liquidation lock release failed for %s", symbol)
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": f"order lock release failed: {type(exc).__name__}",
                    })
                try:
                    self._release_managed_position_guard(position_lock_name, owner=position_lock_owner)
                except Exception as exc:  # noqa: BLE001
                    log.exception("managed-position lock release failed for %s", symbol)
                    report["failures"].append({
                        "symbol": symbol,
                        "reason": f"managed-position lock release failed: {type(exc).__name__}",
                    })
            if abort_after_current:
                break

        return finish("completed" if report["liquidated"] and not report["failures"] else "failed")

    # ── scheduled tick ─────────────────────────────────────────────────
    async def tick(self, *, source: str = "scheduled", requested_by: int | None = None) -> dict:
        from app.trading.execution_context import current_execution, record_error

        settings = get_settings()
        started = time.perf_counter()
        result = {
            "tick_id": uuid.uuid4().hex,
            "source": source,
            "requested_by": requested_by,
            "mode": self.state.mode,
            "revision": _active_revision(),
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "status": "RUNNING",
            "pairs_evaluated": 0,
            "decisions": {"BUY": 0, "SELL": 0, "HOLD": 0},
            "risk_rejections": {},
            "orders": [],
            "orders_submitted": 0,
            "orders_filled": 0,
            "errors": [],
            "reasons": [],
        }
        try:
            storage.record_tick_run(result)
        except Exception as exc:
            log.exception("tick admission persistence failed")
            return {**result, "status": "FAILED", "completed_at": datetime.now(timezone.utc).isoformat(),
                    "errors": [{"stage": "tick_admission", "type": type(exc).__name__}], "reasons": ["database_unavailable"]}
        token = current_execution.set(result)
        evaluated = False
        try:
            if hasattr(settings, "ledger_mode") and settings.ledger_mode != self.state.mode:
                result.update(status="BLOCKED", reasons=["mode_mismatch; offline migration required"])
            else:
                timeout = max(5, int(getattr(settings, "autopilot_tick_timeout_seconds", 50)))
                outcome = await asyncio.wait_for(self._tick_once(), timeout=timeout)
                evaluated = outcome.get("status") in ("executed", "blocked")
                result["reasons"] = outcome.get("reasons", [])
                result["execution"] = outcome.get("execution", {})
                result["risk_rejections"] = {
                    reason: count for reason, count in result["execution"].get("by_reason", {}).items()
                    if not reason.startswith("executed_") and reason not in {"no_signals", "action_hold"}
                }
                result["status"] = {
                    "skipped": "SKIPPED", "blocked": "BLOCKED", "failed": "FAILED",
                }.get(outcome.get("status"), "EXECUTED")
                if outcome.get("status") == "failed" and not result["errors"] and any(
                    reason in result["reasons"] for reason in ("drawdown_circuit_breaker", "emergency_halt")
                ):
                    result["status"] = "BLOCKED"
        except asyncio.TimeoutError as exc:
            record_error("tick_timeout", exc)
            result.update(status="FAILED", reasons=["tick_timeout"])
            self.state.last_error = "autopilot tick timed out; inspect order intents before retrying"
        except asyncio.CancelledError as exc:
            record_error("tick_cancelled", exc)
            result.update(status="FAILED", reasons=["tick_cancelled"])
            raise
        except Exception as exc:
            record_error("tick", exc)
            result.update(status="FAILED", reasons=["technical_error; inspect service logs"])
            log.exception("tick failed")
        finally:
            result["completed_at"] = datetime.now(timezone.utc).isoformat()
            result["duration_seconds"] = round(time.perf_counter() - started, 6)
            result["orders_submitted"] = sum(bool(order.get("submitted")) for order in result["orders"])
            result["orders_filled"] = sum(bool(order.get("filled")) for order in result["orders"])
            if result["errors"]:
                result["status"] = "FAILED"
            try:
                storage.record_tick_run(result)
                if result["status"] == "EXECUTED":
                    storage.kv_set("autopilot_last_success", result["completed_at"])
                # Liveness is "the pipeline evaluated the market", independent
                # of whether a signal was traded or rejected by a protection.
                if evaluated and not result["errors"]:
                    storage.kv_set(LAST_COMPLETED_TICK_KEY, result["completed_at"])
                if result["errors"]:
                    storage.kv_set("autopilot_last_technical_error", {"at": result["completed_at"], "errors": result["errors"]})
                self._save()
            except Exception as exc:
                result["status"] = "FAILED"
                result["errors"].append({"stage": "tick_completion", "type": type(exc).__name__})
                log.exception("tick completion persistence failed")
            current_execution.reset(token)
        return result

    async def _tick_once(self) -> dict:
        """Called by the scheduler. No-op when stopped."""
        tick_started = time.perf_counter()
        if not self.state.running:
            return {"status": "skipped", "reasons": ["autopilot_stopped"], "orders_submitted": 0}
        if self._lock.locked():
            log.info("autopilot tick skipped — previous tick still running")
            return {"status": "skipped", "reasons": ["tick_in_progress"], "orders_submitted": 0}
        # Cross-process guard: if another app instance (e.g. a stray dev server
        # sharing this DB) is mid-tick, skip. This prevents the duplicate-order
        # / negative-balance corruption that an in-process lock alone can't stop.
        # TTL is a crash safety net; we release explicitly in `finally`.
        lease = max(300, int(getattr(get_settings(), "autopilot_tick_timeout_seconds", 50)) + 30)
        if not storage.try_acquire_lock("autopilot_tick", ttl_seconds=lease, owner=self._owner):
            log.info("autopilot tick skipped — another process holds the tick lock")
            return {"status": "skipped", "reasons": ["tick_locked_by_another_process"], "orders_submitted": 0}
        async with self._lock:
            self._tick_debug = {}
            self.state.last_error = ""
            self.state.last_tick_at = datetime.now(timezone.utc)
            try:
                # -1. Ensure paper mode has seeded balance (cold-start after restart).
                if self.state.mode == "paper":
                    try:
                        paper_exchange.ensure_seeded()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("paper balance ensure-seeded failed: %s", exc)
                
                # 0. Ensure LOT_SIZE / MIN_NOTIONAL filters are loaded before any
                #    order is placed. `filters.meets_min` fails OPEN when the
                #    exchangeInfo cache is empty, so a tick that fires before the
                #    app-startup load would submit dust SELLs that Binance rejects
                #    with -1013 LOT_SIZE. The load is idempotent (no-op once
                #    loaded), so this just closes the cold-start window.
                try:
                    await filters.load()
                except Exception as exc:  # noqa: BLE001
                    log.warning("filter load failed at tick start: %s", exc)
                if not filters.loaded:
                    reason = "Binance.US LOT_SIZE/MIN_NOTIONAL filters unavailable"
                    from app.trading.execution_context import record_error
                    record_error("exchange_filters", RuntimeError(reason))
                    self._set_entry_safety_halt(_FILTERS_HALT_KEY, reason)
                    log.critical("%s; new BUY entries blocked", reason)
                else:
                    self._clear_entry_safety_halt(_FILTERS_HALT_KEY)

                # 1. Drawdown circuit breaker.
                try:
                    breaker_tripped = await self._check_circuit_breaker()
                except Exception as exc:  # noqa: BLE001
                    self.state.last_error = f"circuit breaker check failed: {exc}"
                    self._set_entry_safety_halt(
                        _CIRCUIT_BREAKER_FAILURE_KEY, self.state.last_error
                    )
                    log.critical("%s; new BUY entries blocked", self.state.last_error)
                    breaker_tripped = True
                else:
                    self._clear_entry_safety_halt(_CIRCUIT_BREAKER_FAILURE_KEY)

                # Risk exits run on the independent risk loop. Keeping them here
                # too would submit the same protective SELLs from two cadences.

                # 2. Agent signals → execute (skip BUYs if breaker tripped).
                try:
                    signals = await run_all_agents(use_llm=False)
                except Exception as exc:  # noqa: BLE001
                    self.state.last_error = f"agent run failed: {exc}"
                    from app.trading.execution_context import record_error
                    record_error("agents", exc)
                    log.exception("autopilot agent run failed")
                    self._save()
                    return {"status": "failed", "reasons": ["agent_run_failed"], "orders_submitted": 0}
                try:
                    await self._execute(signals, allow_buys=not breaker_tripped)
                finally:
                    self._save()
                    # Explicit ENTRY_HALTED vs SYSTEM_OFFLINE distinction: the
                    # breaker/emergency-halt/tick-protection flags above only
                    # ever block NEW BUYS inside _execute — the scheduler,
                    # this tick, the independent risk loop, watchdog, and
                    # reconciliation all keep running regardless. Persist one
                    # explicit, single-source-of-truth status so that fact is
                    # visible externally (API/dashboard) instead of only
                    # implicit in the code structure. `system_offline` is
                    # always False here on purpose — the very fact this line
                    # is executing proves the system is online; true offline
                    # detection is the watchdog's heartbeat-staleness checks
                    # (trade_loop_alive/risk_loop_alive), not a flag a dead
                    # process would have to set for itself.
                    try:
                        reasons = []
                        if breaker_tripped:
                            reasons.append("drawdown_circuit_breaker")
                        entry_block_reason = self._entry_block_reason()
                        if entry_block_reason:
                            reasons.append(entry_block_reason)
                        storage.kv_set("entry_status", {
                            "entry_halted": bool(reasons),
                            "reasons": reasons,
                            "system_offline": False,
                            "checked_at": datetime.now(timezone.utc).isoformat(),
                        })
                    except Exception as exc:  # noqa: BLE001
                        log.debug("entry_status persist failed: %s", exc)
                submitted = sum(
                    bool(entry.get("submitted"))
                    for entry in self._tick_debug.get("per_symbol", {}).values()
                ) + self._tick_debug.get("by_reason", {}).get("executed_sell", 0)
                outcome_reasons = reasons + list(self._tick_debug.get("by_reason", {}))
                if self.state.last_error:
                    outcome_reasons.append("tick_error; inspect service logs")
                return {
                    "status": (
                        "executed" if submitted else
                        "blocked" if signals else "executed"
                    ),
                    "orders_submitted": submitted,
                    "reasons": outcome_reasons,
                    "execution": self._tick_debug,
                    "last_tick_at": self.state.last_tick_at.isoformat(),
                }
            finally:
                exchange_telemetry.record_stage("tick", time.perf_counter() - tick_started)
                storage.release_lock("autopilot_tick", owner=self._owner)

    # ── risk gates ─────────────────────────────────────────────────────
    def _halt_entries_for_unverified_exit_inputs(self) -> None:
        try:
            from app.trading import watchdog

            watchdog.trigger_emergency_halt(
                "risk exits could not verify exchange balances",
                level="new_entries_blocked",
            )
        except Exception as halt_exc:  # noqa: BLE001
            log.error("failed to engage halt after balance verification failure: %s", halt_exc)

    async def _live_exit_balances(
        self, bases: set[str]
    ) -> tuple[dict[str, tuple[Decimal, Decimal]], dict[str, str], Exception | None]:
        """Verified (total, free) balances per base asset for LIVE protective exits.

        The strict whole-account snapshot is used when it validates (absent assets
        then mean a verified zero). If it fails, each requested asset is validated
        in isolation from the raw account payload so one unrelated bad holding
        cannot suppress exits for other positions; assets that cannot be verified
        are returned in ``invalid`` and must not be traded. Returns
        ``(verified, invalid, account_snapshot_error)``; account fetch failures raise.
        """
        try:
            snap = await portfolio_snapshot(mode="live")
            validate_live_snapshot(snap)
            total = balance_map(snap.get("all_balances"), "total balances")
            free = balance_map(snap.get("free_balances"), "free balances")
            if set(total) != set(free) or any(
                free[asset] > qty for asset, qty in total.items()
            ):
                raise ValueError("contradictory risk-loop balances")
        except Exception as exc:  # noqa: BLE001
            snapshot_error = exc
        else:
            zero = Decimal("0")
            return {base: (total.get(base, zero), free.get(base, zero)) for base in bases}, {}, None
        account = await BinanceUSClient().account()
        verified: dict[str, tuple[Decimal, Decimal]] = {}
        invalid: dict[str, str] = {}
        for base in bases:
            try:
                verified[base] = exchange_asset_balance(account, base)
            except ValueError as exc:
                invalid[base] = str(exc)
        return verified, invalid, snapshot_error

    async def _run_risk_gates(self) -> dict:
        failures = []
        positions = [p for p in storage.all_positions() if p["mode"] == self.state.mode]
        if not positions:
            return {"success": True, "positions_evaluated": 0, "errors": []}
        # Actual free balances — risk exits must sell what the exchange really
        # holds, not the recorded position qty. A market BUY pays its fee out of
        # the received base asset (book 45 XLM, free 44.991), so selling the
        # book qty triggers a -2010 "insufficient balance" rejection on every
        # tick and a stop-loss/take-profit can never clear. Clamp to free.
        free_balances: dict[str, Decimal] = {}
        total_balances: dict[str, Decimal] = {}
        entry_ts_by_symbol = {p["symbol"]: str(p.get("entry_ts") or "") for p in positions}
        # Track whether the fetch actually succeeded. A missing key then means
        # "the exchange holds zero of this coin" (a zombie book position) rather
        # than "balance unknown" — the two require opposite handling below.
        balances_known = False
        if self.state.mode == "live":
            # Each position is verified on its own record and its own base-asset
            # balance, so one invalid record or unrelated unpriceable holding
            # cannot suppress protective exits for other positions. Any
            # verification failure still blocks new entries (halt + unhealthy
            # iteration), exactly as a whole-account failure always has.
            verified_positions = []
            for position in positions:
                try:
                    live_position_values(position)
                except ValueError as exc:
                    log.error("risk exit skipped for %s: invalid position record (%s)",
                              position.get("symbol"), exc)
                    failures.append({
                        "stage": "position", "symbol": position.get("symbol"),
                        "type": "InvalidPosition",
                    })
                else:
                    verified_positions.append(position)
            bases = {str(p["symbol"]).removesuffix("USDT") for p in verified_positions}
            try:
                verified, invalid, snapshot_error = (
                    await self._live_exit_balances(bases) if bases else ({}, {}, None)
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("risk-gate financial input verification failed: %s", exc)
                self._halt_entries_for_unverified_exit_inputs()
                return {
                    "success": False, "positions_evaluated": 0,
                    "errors": failures + [{"stage": "balances", "type": type(exc).__name__}],
                }
            if snapshot_error is not None:
                log.warning(
                    "whole-account snapshot failed (%s); evaluating exits per position",
                    snapshot_error,
                )
                failures.append({"stage": "account_snapshot", "type": type(snapshot_error).__name__})
            positions = []
            for position in verified_positions:
                base = str(position["symbol"]).removesuffix("USDT")
                if base in invalid:
                    log.error("risk exit skipped for %s: balance unverified (%s)",
                              position["symbol"], invalid[base])
                    failures.append({
                        "stage": "balances", "symbol": position["symbol"],
                        "type": "BalanceUnverified",
                    })
                    continue
                total_balances[base], free_balances[base] = verified[base]
                positions.append(position)
            if failures:
                self._halt_entries_for_unverified_exit_inputs()
            balances_known = True
        else:
            try:
                snap = await portfolio_snapshot(mode=self.state.mode)
                balance_source = snap.get("free_balances") or snap.get("all_balances") or {}
                free_balances = {a: Decimal(str(q)) for a, q in balance_source.items()}
                total_balances = {
                    a: Decimal(str(q)) for a, q in (snap.get("all_balances") or {}).items()
                }
                balances_known = True
            except Exception as exc:  # noqa: BLE001
                log.warning("risk-gate financial input verification failed: %s", exc)
                self._halt_entries_for_unverified_exit_inputs()
                return {"success": False, "positions_evaluated": 0, "errors": [{"stage": "balances", "type": type(exc).__name__}]}
        prices: dict[str, Decimal] = {}
        atr_by_symbol: dict[str, float] = {}
        for pos in positions:
            try:
                prices[pos["symbol"]] = await self._price(pos["symbol"])
            except Exception as exc:  # noqa: BLE001
                log.warning("price fetch failed for %s: %s", pos["symbol"], exc)
                failures.append({"stage": "price", "symbol": pos["symbol"], "type": type(exc).__name__})
            # Best-effort ATR% drives the ATR-scaled hard stop; a None here just
            # falls back to the fixed stop_loss_pct inside evaluate_exits.
            atr = await self._atr_pct(pos["symbol"])
            if atr is not None:
                atr_by_symbol[pos["symbol"]] = atr
        exits = risk.evaluate_exits(positions=positions, prices=prices, atr_pct=atr_by_symbol)
        position_by_symbol = {position["symbol"]: position for position in positions}

        async def _process_risk_exit(ex) -> None:
            try:
                current_position = None
                if self.state.mode == "live":
                    expected_position = position_by_symbol.get(ex.symbol)
                    current_position = storage.get_position(ex.symbol, mode=self.state.mode)
                    if (
                        not expected_position
                        or not current_position
                        or current_position.get("entry_ts") != expected_position.get("entry_ts")
                        or Decimal(str(current_position.get("qty") or 0))
                        != Decimal(str(expected_position.get("qty") or 0))
                    ):
                        log.info(
                            "risk-exit skipped for %s: position changed before lock acquisition",
                            ex.symbol,
                        )
                        return
                price = prices.get(ex.symbol) or await self._price(ex.symbol)
                base = ex.symbol.removesuffix("USDT")
                # Protective stop (flag+canary gated): the resting stop LOCKS the
                # base balance. If it already fired, record THAT exit (no double
                # sell); else cancel it so the SELL has the balance, and treat the
                # now-freed total as sellable (so a merely-locked position is
                # never false-stale-closed).
                if self._stop_allowed(ex.symbol) and balances_known:
                    _ets = entry_ts_by_symbol.get(ex.symbol, "")
                    fill = await self._detect_stop_fill(ex.symbol, _ets)
                    if fill is None and position_is_quarantined(ex.symbol):
                        failures.append({
                            "stage": "protective_stop", "symbol": ex.symbol,
                            "type": "Quarantined",
                        })
                        return
                    if fill is not None:
                        if (
                            fill.get("status") != "FILLED"
                            or Decimal(str(fill.get("executed_qty") or 0))
                            != Decimal(str(current_position.get("qty") or 0))
                        ):
                            quarantine_position(ex.symbol, "partial or ambiguous protective stop fill")
                            failures.append({
                                "stage": "protective_stop",
                                "symbol": ex.symbol,
                                "type": "PartialOrAmbiguousStopFill",
                            })
                            log.critical(
                                "protective stop outcome for %s is partial or ambiguous; "
                                "market SELL blocked",
                                ex.symbol,
                            )
                            return
                        await self._record_exchange_stop_exit(ex.symbol, fill)
                        return
                    cancel_state = await self._cancel_stop_before_exit(ex.symbol, _ets)
                    if cancel_state not in {"canceled", "absent"}:
                        quarantine_position(ex.symbol, f"protective stop cancellation: {cancel_state}")
                        failures.append({
                            "stage": "protective_stop",
                            "symbol": ex.symbol,
                            "type": f"StopCancel{cancel_state.title()}",
                        })
                        log.critical(
                            "protective stop for %s not verified canceled (%s); "
                            "market SELL blocked",
                            ex.symbol, cancel_state,
                        )
                        return
                    if self.state.mode == "live":
                        fresh_verified, _invalid, _snapshot_error = await self._live_exit_balances({base})
                        if base not in fresh_verified:
                            quarantine_position(ex.symbol, "post-cancellation balance unavailable")
                            failures.append({
                                "stage": "protective_stop",
                                "symbol": ex.symbol,
                                "type": "PostCancelBalanceUnavailable",
                            })
                            return
                        fresh_total, fresh_free_qty = fresh_verified[base]
                    else:
                        fresh = await portfolio_snapshot(mode=self.state.mode)
                        fresh_balances = fresh.get("all_balances")
                        if not isinstance(fresh_balances, dict):
                            quarantine_position(ex.symbol, "post-cancellation balance unavailable")
                            failures.append({
                                "stage": "protective_stop",
                                "symbol": ex.symbol,
                                "type": "PostCancelBalanceUnavailable",
                            })
                            return
                        fresh_total = Decimal(str(fresh_balances.get(base, 0)))
                        fresh_free = fresh.get("free_balances")
                        if not isinstance(fresh_free, dict):
                            fresh_free = fresh_balances
                        fresh_free_qty = Decimal(str(fresh_free.get(base, 0)))
                    if fresh_total != total_balances.get(base, Decimal("0")):
                        quarantine_position(ex.symbol, "post-cancellation balance changed")
                        failures.append({
                            "stage": "protective_stop",
                            "symbol": ex.symbol,
                            "type": "PostCancelBalanceChanged",
                        })
                        return
                    open_orders = await BinanceUSClient().open_orders(ex.symbol)
                    if not isinstance(open_orders, list) or open_orders:
                        quarantine_position(ex.symbol, "post-cancellation open orders not clear")
                        failures.append({
                            "stage": "protective_stop",
                            "symbol": ex.symbol,
                            "type": "PostCancelOpenOrders",
                        })
                        return
                    free_balances[base] = fresh_free_qty
                    total_balances[base] = fresh_total
                # When the balance fetch succeeded, a missing asset means the
                # exchange holds zero of it — a zombie book position. Use 0 so
                # the cleanup branch below closes it instead of submitting a
                # doomed full-qty SELL that Binance rejects with -2010 forever.
                # A failed balance fetch returns above; no unverified SELL is
                # ever submitted from the risk loop.
                if balances_known:
                    avail = free_balances.get(base, Decimal("0"))
                else:
                    avail = None
                if self.state.mode == "live" and avail is not None:
                    sell_qty = min(ex.qty, avail, Decimal(str(current_position["qty"])))
                elif avail is not None and ex.reason in _PARTIAL_EXIT_REASONS:
                    sell_qty = min(ex.qty, avail)
                else:
                    if avail is not None and avail > ex.qty:
                        log.warning(
                            "risk-exit %s: free=%s exceeds tracked book=%s — "
                            "selling the full free balance so nothing is left "
                            "stranded untracked", ex.symbol, avail, ex.qty,
                        )
                    sell_qty = ex.qty if avail is None else avail
                qty = filters.round_qty(ex.symbol, sell_qty)
                if qty <= 0 or not filters.meets_min(ex.symbol, qty, price):
                    if self.state.mode == "live" and avail is not None and avail < ex.qty:
                        quarantine_position(ex.symbol, "risk exit balance below exchange minimum")
                        storage.mark_reconciliation_unresolved(
                            mode="live", symbol=ex.symbol,
                            reason="risk_exit_balance_below_exchange_minimum",
                            position_qty=Decimal(str(current_position["qty"])),
                            exchange_qty=total_balances.get(base),
                            entry_ts=str(current_position.get("entry_ts") or ""),
                            evidence={"free_qty": str(avail), "exit_qty": str(ex.qty)},
                        )
                        self._halt_entries_for_unverified_exit_inputs()
                        failures.append({"stage": "risk_exit", "symbol": ex.symbol, "type": "UnresolvedDust"})
                    elif avail is not None and avail < ex.qty:
                        log.warning(
                            "risk-exit %s: book qty=%s > free=%s and remainder "
                            "below min — closing stale position", ex.symbol, ex.qty, avail,
                        )
                        try:
                            # The exchange holds ~none of this — the book row is
                            # phantom. Booking at the current price fabricates a
                            # win/loss on a position we don't actually hold, which
                            # corrupts realized PnL, win-rate and agent stats.
                            # Close at the entry price so realized PnL is ~0
                            # (bookkeeping cleanup, not a real trade).
                            stale_pos = storage.get_position(ex.symbol, mode=self.state.mode)
                            book_exit_price = Decimal(
                                str((stale_pos or {}).get("entry_price") or price)
                            )
                            storage.close_position(
                                symbol=ex.symbol, mode=self.state.mode, exit_price=book_exit_price,
                                exit_reason=f"{ex.reason}_stale_dust",
                            )
                            risk.clear_hwm(ex.symbol)
                            risk.clear_tp1(ex.symbol)
                            risk.clear_tp2(ex.symbol)
                        except Exception as exc:  # noqa: BLE001
                            log.warning("stale close failed for %s: %s", ex.symbol, exc)
                    else:
                        log.info("risk-exit %s skipped: filters reject qty=%s", ex.symbol, qty)
                    storage.record_tick_audit(
                        mode=self.state.mode,
                        symbol=ex.symbol,
                        timeframe="risk",
                        action="SELL",
                        score=100,
                        executed=False,
                        reason=f"risk_exit_skip:{ex.reason}",
                        indicators={
                            "entry_qty": str(ex.qty),
                            "free_qty": str(avail) if avail is not None else None,
                            "rounded_qty": str(qty),
                            "price": str(price),
                        },
                        filters={"meets_min": False},
                    )
                    return
                log.warning("RISK EXIT %s reason=%s qty=%s price=%s (book=%s free=%s)",
                            ex.symbol, ex.reason, qty, price, ex.qty, avail)
                order = await self._submit(
                    ex.symbol, OrderSide.SELL, qty, [f"risk:{ex.reason}"],
                    _managed_position_lock_held=True,
                )
                if position_is_quarantined(ex.symbol):
                    failures.append({
                        "stage": "risk_exit", "symbol": ex.symbol,
                        "type": "Quarantined",
                    })
                    return
                storage.record_tick_audit(
                    mode=self.state.mode,
                    symbol=ex.symbol,
                    timeframe="risk",
                    action="SELL",
                    score=100,
                    executed=self._order_filled(order),
                    reason=f"risk_exit:{ex.reason}",
                    indicators={
                        "entry_qty": str(ex.qty),
                        "free_qty": str(avail) if avail is not None else None,
                        "rounded_qty": str(qty),
                        "price": str(price),
                    },
                    filters={"meets_min": True},
                )
                if self._order_filled(order):
                    if ex.reason == "take_profit_1":
                        risk.mark_tp1_taken(ex.symbol)
                        await self._replace_stop_remaining(ex.symbol, entry_ts_by_symbol.get(ex.symbol, ""))
                    elif ex.reason == "take_profit_2":
                        risk.mark_tp2_taken(ex.symbol)
                        await self._replace_stop_remaining(ex.symbol, entry_ts_by_symbol.get(ex.symbol, ""))
                    else:
                        risk.clear_hwm(ex.symbol)
                        risk.clear_tp1(ex.symbol)
                        risk.clear_tp2(ex.symbol)
                else:
                    quarantine_position(
                        ex.symbol, "risk SELL outcome unresolved",
                        order.client_order_id if order else None,
                    )
                    failures.append({"stage": "risk_exit", "symbol": ex.symbol, "type": "UnfilledOrder"})
                    log.error(
                        "RISK EXIT %s did NOT fill (status=%s) — position remains "
                        "open, will retry next tick", ex.symbol,
                        getattr(order, "status", None),
                    )
            except Exception as exc:  # noqa: BLE001
                quarantine_position(ex.symbol, f"risk exit failed: {type(exc).__name__}")
                log.exception("risk-exit failed for %s: %s", ex.symbol, exc)
                failures.append({"stage": "risk_exit", "symbol": ex.symbol, "type": type(exc).__name__})

        for ex in exits:
            if self.state.mode != "live":
                await _process_risk_exit(ex)
                continue
            try:
                acquired, lock_name, lock_owner = self._acquire_managed_position_guard(
                    ex.symbol, "risk-loop"
                )
            except Exception as exc:  # noqa: BLE001
                failures.append({
                    "stage": "managed_position_lock",
                    "symbol": ex.symbol,
                    "type": type(exc).__name__,
                })
                continue
            if not acquired:
                failures.append({
                    "stage": "managed_position_lock",
                    "symbol": ex.symbol,
                    "type": "LockBusy",
                })
                continue
            try:
                await _process_risk_exit(ex)
            finally:
                self._release_managed_position_guard(lock_name, owner=lock_owner)

        # Ensure every allowlisted live position carries its exchange-native
        # backstop and ratchet it up. No-op unless the canary flag covers a
        # symbol; isolated so a stop error never blocks risk exits.
        try:
            stop_summary = await self.reconcile_protective_stops()
            failed_stops = stop_summary.get("failed", []) if isinstance(stop_summary, dict) else []
            if failed_stops:
                failures.append({
                    "stage": "protective_stops",
                    "type": "ReconciliationFailed",
                    "symbols": failed_stops,
                })
        except Exception as exc:  # noqa: BLE001
            log.exception("protective-stop reconcile failed: %s", exc)
            failures.append({"stage": "protective_stops", "type": type(exc).__name__})
        return {"success": not failures, "positions_evaluated": len(prices), "errors": failures}

    async def _check_circuit_breaker(self) -> bool:
        drawdown_halt = storage.kv_get(_DRAWDOWN_HALT_KEY) or {}
        if isinstance(drawdown_halt, dict) and drawdown_halt.get("active"):
            self.state.last_error = (
                "DRAWDOWN BREAKER HALTED — explicit operator recovery required "
                "before new BUYs can resume"
            )
            log.warning(self.state.last_error)
            return True
        try:
            snap = await portfolio_snapshot(mode=self.state.mode)
            if self.state.mode == "live":
                validate_live_snapshot(snap)
        except Exception as exc:  # noqa: BLE001
            self.state.last_error = f"breaker portfolio fetch failed: {exc}; new BUYs halted"
            from app.trading.execution_context import record_error
            record_error("circuit_breaker", exc)
            log.critical(self.state.last_error)
            return True
        tripped, dd = risk.is_circuit_breaker_tripped(
            starting_balance=self.state.starting_balance_usdt,
            current_balance=Decimal(str(snap["total_usdt"])),
        )
        legacy_halt = "DRAWDOWN BREAKER TRIPPED" in self.state.last_error
        if tripped:
            self.state.last_error = (
                f"DRAWDOWN BREAKER TRIPPED at {dd:.1%} — new BUYs halted"
            )
            storage.kv_set(
                _DRAWDOWN_HALT_KEY,
                self._drawdown_halt_record(dd, Decimal(str(snap["total_usdt"]))),
            )
            log.warning(self.state.last_error)
            return True
        if legacy_halt:
            storage.kv_set(
                _DRAWDOWN_HALT_KEY,
                self._drawdown_halt_record(dd, Decimal(str(snap["total_usdt"])), legacy=True),
            )
            self.state.last_error = (
                "DRAWDOWN BREAKER legacy halt preserved — explicit operator recovery "
                "required before new BUYs can resume"
            )
            log.warning(self.state.last_error)
            return True

        # Distinct from cumulative drawdown: halts new BUYs once TODAY's
        # realized losses exceed daily_loss_limit_pct of starting equity.
        # Existing positions are still protected/managed either way.
        daily_tripped, today_pnl = risk.is_daily_loss_limit_tripped(
            mode=self.state.mode,
            starting_balance=self.state.starting_balance_usdt,
        )
        if daily_tripped:
            self.state.last_error = (
                f"DAILY LOSS LIMIT TRIPPED (today's realized pnl={today_pnl:.2f}) — new BUYs halted"
            )
            log.warning(self.state.last_error)
            return True
        return False

    def _drawdown_halt_record(
        self, drawdown_pct: float, current_equity: Decimal, *, legacy: bool = False
    ) -> dict:
        s = get_settings()
        risk_limits = {
            "max_position_pct": s.max_position_pct,
            "max_open_positions": s.max_open_positions,
            "max_long_exposure_pct": s.max_long_exposure_pct,
            "drawdown_circuit_breaker_pct": s.drawdown_circuit_breaker_pct,
            "daily_loss_limit_pct": s.daily_loss_limit_pct,
            "profitstream_score_threshold": s.profitstream_score_threshold,
        }
        config_hash = hashlib.sha256(
            json.dumps(risk_limits, sort_keys=True).encode("ascii")
        ).hexdigest()
        return {
            "active": True,
            "triggered_at": datetime.now(timezone.utc).isoformat(),
            "legacy": legacy,
            "drawdown_pct": drawdown_pct,
            "drawdown_limit_pct": s.drawdown_circuit_breaker_pct,
            "baseline_equity_usdt": str(self.state.starting_balance_usdt),
            "current_equity_usdt": str(current_equity),
            "bot_revision": _active_revision(),
            "risk_limits": risk_limits,
            "config_hash": config_hash,
        }

    async def resume_after_drawdown_halt(self, *, reason: str) -> None:
        """Explicitly rebaseline after an operator-approved drawdown recovery.

        This never runs from startup, watchdog recovery, or configuration reload.
        It only records the decision and permits subsequent eligible entries.
        """
        if not reason.strip():
            raise ValueError("drawdown recovery requires an operator reason")
        accounting_status = storage.kv_get("accounting_status") or {}
        if not isinstance(accounting_status, dict) or not accounting_status.get("verified"):
            raise RuntimeError(
                "drawdown recovery requires verified authoritative accounting; "
                "deposits, withdrawals, and transfers must be reconciled first"
            )
        halt = storage.kv_get(_DRAWDOWN_HALT_KEY) or {}
        if not isinstance(halt, dict) or not halt.get("active"):
            raise RuntimeError("drawdown breaker is not persistently halted")
        snap = await portfolio_snapshot(mode=self.state.mode)
        if self.state.mode == "live":
            validate_live_snapshot(snap)
        current_equity = Decimal(str(snap["total_usdt"]))
        previous_drawdown = halt.get("drawdown_pct")
        halt.update({
            "active": False,
            "operator_action": "explicit_rebaseline",
            "operator_reason": reason.strip(),
            "recovered_at": datetime.now(timezone.utc).isoformat(),
            "previous_drawdown_pct": previous_drawdown,
            "new_baseline_equity_usdt": str(current_equity),
            "accounting_verification": accounting_status,
        })
        self.state.starting_balance_usdt = current_equity
        self.state.last_error = ""
        self.state.last_action = "drawdown recovery approved; baseline re-established"
        storage.kv_set(_DRAWDOWN_HALT_KEY, halt)
        trade_audit_logger.log_event(
            mode=self.state.mode,
            symbol="PORTFOLIO",
            signal="DRAWDOWN_RECOVERY",
            risk_passed=True,
            final_outcome="operator_recovery",
            detail=halt,
        )
        self._save()
        log.warning("drawdown recovery recorded; new entries remain subject to all other gates")

    # ── execution ──────────────────────────────────────────────────────
    async def _execute_signal(self, symbol: str, sig, *, allow_buys: bool) -> tuple[bool, str]:
        """Execute one aggregated signal through Validate -> Risk -> Execute -> Log."""
        s = get_settings()
        if (
            sig.action == SignalAction.BUY
            and getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED)
            != EntryStatus.BUY_CONFIRMED
        ):
            reason = "BUY entry confirmation missing"
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=False,
                execution_attempted=False,
                final_outcome=f"rejected: {reason}",
                detail={"entry_status": str(getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED))},
            )
            return False, reason
        snap = await portfolio_snapshot(mode=self.state.mode)
        if self.state.mode == "live":
            validate_live_snapshot(snap)
        balance_source = snap.get("free_balances") or snap.get("all_balances") or {}
        balances: dict[str, Decimal] = {
            asset: Decimal(str(qty)) for asset, qty in balance_source.items()
        }
        usdt_free = Decimal(str(snap["usdt_cash"]))
        total_eq = Decimal(str(snap["total_usdt"]))
        open_positions = [
            p for p in storage.all_positions() if p["mode"] == self.state.mode
        ]
        if self.state.mode == "live":
            for position in open_positions:
                live_position_values(position)
        position_exists = any(p["symbol"] == symbol for p in open_positions)

        if sig.action == SignalAction.HOLD:
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                position_exists=position_exists,
                available_balance=usdt_free,
                final_outcome="rejected: hold",
                detail={"reason": "signal_hold"},
            )
            return False, "hold"

        if sig.confidence < s.min_signal_confidence:
            reason = "Confidence below threshold"
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                position_exists=position_exists,
                available_balance=usdt_free,
                final_outcome=f"rejected: {reason}",
                detail={"threshold": s.min_signal_confidence},
            )
            return False, reason

        if sig.action == SignalAction.BUY and not allow_buys:
            reason = "Max exposure exceeded"
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=False,
                position_exists=position_exists,
                available_balance=usdt_free,
                final_outcome=f"rejected: {reason}",
            )
            return False, reason

        if sig.action == SignalAction.BUY and position_exists:
            reason = "Position already exists"
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=True,
                position_exists=True,
                available_balance=usdt_free,
                final_outcome=f"rejected: {reason}",
            )
            return False, reason

        if sig.action == SignalAction.SELL:
            base = symbol.removesuffix("USDT")
            free = balances.get(base, Decimal("0"))
            tracked_qty = next(
                (
                    Decimal(str(p.get("qty") or 0))
                    for p in open_positions
                    if p["symbol"] == symbol and p["mode"] == self.state.mode
                ),
                Decimal("0"),
            )
            sell_qty = min(tracked_qty, free)
            if tracked_qty <= 0:
                reason = "SELL rejected: no tracked position"
                trade_audit_logger.log_event(
                    mode=self.state.mode, symbol=symbol, signal=sig.action.value,
                    confidence=float(sig.confidence), risk_passed=False,
                    position_exists=False, available_balance=free,
                    execution_attempted=False, final_outcome=f"rejected: {reason}",
                )
                return False, reason
            if sell_qty <= 0:
                reason = "SELL rejected: no exchange balance"
                trade_audit_logger.log_event(
                    mode=self.state.mode,
                    symbol=symbol,
                    signal=sig.action.value,
                    confidence=float(sig.confidence),
                    risk_passed=True,
                    position_exists=True,
                    available_balance=free,
                    execution_attempted=False,
                    final_outcome=f"rejected: {reason}",
                )
                return False, reason
            order = await self._submit(symbol, OrderSide.SELL, sell_qty, list(getattr(sig, "contributing_agents", []) or []))
            ok = self._order_filled(order)
            reached_exchange, response_label, outcome = self._order_outcome_labels(order)
            if getattr(sig, "decision_id", None) is not None:
                storage.update_tick_execution(
                    sig.decision_id,
                    outcome=outcome,
                    submitted=reached_exchange,
                    filled=ok,
                    client_order_id=getattr(order, "client_order_id", None) if order else None,
                    risk_passed=True,
                )
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=True,
                position_exists=position_exists,
                available_balance=sell_qty,
                execution_attempted=reached_exchange,
                min_notional_passed=True,
                binance_response=response_label,
                final_outcome=outcome,
                detail={"order_id": getattr(order, "exchange_order_id", None) if order else None},
            )
            return ok, outcome

        # BUY path
        entry_block_reason = self._entry_block_reason()
        if entry_block_reason:
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=False,
                position_exists=position_exists,
                available_balance=usdt_free,
                final_outcome=f"rejected: {entry_block_reason}",
            )
            return False, entry_block_reason

        long_exposure_pct = float(
            (total_eq - usdt_free) / total_eq if total_eq > 0 else Decimal("0")
        )
        open_count = len(open_positions)
        ok_risk, why = risk.can_open_new_position(
            open_positions=open_count,
            long_exposure_pct=long_exposure_pct,
        )
        if not ok_risk:
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=False,
                position_exists=position_exists,
                available_balance=usdt_free,
                final_outcome="rejected: Max exposure exceeded",
                detail={"reason": why},
            )
            return False, why

        atr_pct = await self._atr_pct(symbol)
        eff_pct = risk.volatility_scaled_pct(s.max_position_pct, atr_pct)
        per_trade_usdt = usdt_free * Decimal(str(eff_pct))
        if per_trade_usdt < 10:
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=True,
                position_exists=position_exists,
                available_balance=usdt_free,
                min_notional_passed=False,
                final_outcome="rejected: No available funds",
                detail={"required_min_usdt": 10, "computed_usdt": str(per_trade_usdt)},
            )
            return False, "No available funds"

        plan = await self._buy_order_plan(symbol, per_trade_usdt)
        meets_min = bool(plan["meets_min"])
        if not meets_min:
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal=sig.action.value,
                confidence=float(sig.confidence),
                risk_passed=True,
                position_exists=position_exists,
                available_balance=usdt_free,
                min_notional_passed=False,
                final_outcome="rejected: Min notional check failed",
                detail={"plan": _jsonable(plan)},
            )
            return False, "Min notional check failed"

        order = await self._submit(
            symbol,
            OrderSide.BUY,
            plan["rounded_qty"],
            list(getattr(sig, "contributing_agents", []) or []),
            entry_status=getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED),
        )
        ok = self._order_filled(order)
        reached_exchange, response_label, outcome = self._order_outcome_labels(order)
        if getattr(sig, "decision_id", None) is not None:
            storage.update_tick_execution(
                sig.decision_id,
                outcome=outcome,
                submitted=reached_exchange,
                filled=ok,
                client_order_id=getattr(order, "client_order_id", None) if order else None,
                risk_passed=True,
            )
        trade_audit_logger.log_event(
            mode=self.state.mode,
            symbol=symbol,
            signal=sig.action.value,
            confidence=float(sig.confidence),
            risk_passed=True,
            position_exists=position_exists,
            available_balance=usdt_free,
            min_notional_passed=True,
            execution_attempted=reached_exchange,
            binance_response=response_label,
            final_outcome=outcome,
            detail={"plan": _jsonable(plan), "order_id": getattr(order, "exchange_order_id", None) if order else None},
        )
        return ok, outcome

    async def _execute(self, signals, *, allow_buys: bool = True) -> None:
        skip_counter: Counter[str] = Counter()
        tick_debug: dict[str, dict] = {}

        def _bump(reason: str, sym: str = "", detail: str = "") -> None:
            skip_counter[reason] += 1
            if sym:
                entry = tick_debug.setdefault(sym, {})
                entry["reason"] = reason
                entry["detail"] = detail

        def _entry(sym: str, sig=None) -> dict:
            entry = tick_debug.setdefault(sym, {})
            if sig is not None:
                entry.setdefault("action", getattr(sig.action, "value", str(sig.action)))
                entry.setdefault("confidence", float(sig.confidence))
                entry.setdefault(
                    "entry_status",
                    getattr(getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED), "value",
                            getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED)),
                )
                entry.setdefault(
                    "agents", list(getattr(sig, "contributing_agents", []) or [])
                )
                entry.setdefault("quality_score", getattr(sig, "quality_score", None))
            entry.setdefault("filters", {})
            return entry

        def _set_filter(sym: str, name: str, ok: bool, detail: str, sig=None) -> None:
            entry = _entry(sym, sig)
            entry["filters"][name] = {"ok": ok, "detail": detail}

        def _set_sizing(sym: str, payload: dict, sig=None) -> None:
            entry = _entry(sym, sig)
            entry["sizing"] = _jsonable(payload)

        def _finish(sym: str, reason: str, detail: str, *, submitted: bool, sig=None) -> None:
            entry = _entry(sym, sig)
            entry["final_reason"] = reason
            entry["submitted"] = submitted
            _bump(reason, sym, detail)
            audit_detail = {"detail": detail, **_jsonable(entry)}
            min_notional_info = (entry.get("filters") or {}).get("min_notional") or {}
            min_notional_passed = min_notional_info.get("ok") if min_notional_info else None
            signal_val = entry.get("action") or (getattr(sig.action, "value", "HOLD") if sig is not None else "HOLD")
            confidence = entry.get("confidence")
            balances = (
                snap.get("free_balances") or snap.get("all_balances")
                if isinstance(snap, dict) else {}
            )
            avail = Decimal(str(snap.get("usdt_cash", "0"))) if isinstance(snap, dict) else Decimal("0")
            if signal_val == SignalAction.SELL.value:
                base = sym.removesuffix("USDT")
                avail = Decimal(str((balances or {}).get(base, 0)))
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=sym,
                signal=signal_val,
                confidence=float(confidence) if confidence is not None else None,
                risk_passed=(reason not in {
                    "risk_cap", "breaker_tripped", "entry_confirmation",
                }),
                position_exists=bool(sym in held_symbols),
                available_balance=avail,
                min_notional_passed=min_notional_passed,
                execution_attempted=submitted,
                # submitted=True is only passed after a confirmed fill; internal
                # gate rejections never reach Binance and must not look like it.
                binance_response=("FILLED" if submitted else "NOT_SUBMITTED"),
                exception=None,
                final_outcome=reason,
                detail=audit_detail,
            )
            if entry.get("action") == SignalAction.BUY.value:
                log.info("[BUY_TRACE] %s %s", sym, json.dumps(_jsonable(entry), sort_keys=True))

        if not signals:
            _bump("no_signals")
            self._persist_skip_stats(skip_counter, tick_debug, total=0)
            log.info("autopilot tick: no aggregated signals produced")
            return
        s = get_settings()
        try:
            snap = await portfolio_snapshot(mode=self.state.mode)
            if self.state.mode == "live":
                validate_live_snapshot(snap)
        except Exception as exc:  # noqa: BLE001
            self.state.last_error = f"portfolio fetch failed: {exc}"
            from app.trading.execution_context import record_error
            record_error("portfolio", exc)
            log.exception("autopilot portfolio fetch failed")
            return

        usdt_free = Decimal(str(snap["usdt_cash"]))
        total_eq = Decimal(str(snap["total_usdt"]))

        # Dynamic confidence bar — the online regime model leans the entry
        # threshold up (risk-off) or down (risk-on), bounded so it can't
        # override the technicals-based core. Computed once per tick.
        min_conf = s.min_signal_confidence
        if s.dynamic_threshold_enabled:
            delta, info = online_regime.threshold_delta()
            min_conf = max(0.0, min(1.0, s.min_signal_confidence + delta))
            log.info(
                "[REGIME] dynamic min_confidence=%.3f (base=%.2f) %s",
                min_conf, s.min_signal_confidence, info,
            )
        long_exposure_pct = float(
            (total_eq - usdt_free) / total_eq if total_eq > 0 else Decimal("0")
        )
        balance_source = snap.get("free_balances") or snap.get("all_balances") or {}
        balances: dict[str, Decimal] = {
            asset: Decimal(str(qty)) for asset, qty in balance_source.items()
        }
        open_positions = [
            p for p in storage.all_positions() if p["mode"] == self.state.mode
        ]
        open_count, held_symbols = await self._count_non_dust_positions(
            open_positions=open_positions,
            balances=balance_map(snap["all_balances"], "total balances") if self.state.mode == "live" else balances,
        )
        now = datetime.now(timezone.utc)
        cooldown = timedelta(minutes=s.buy_cooldown_minutes)
        risk_manager = RiskManager()

        # ML quality gate — load the learned model once per tick. Trades whose
        # predicted win-probability is below the threshold are skipped. Loaded
        # lazily so a freshly retrained model is picked up next tick.
        ml_model = None
        ml_model_version: Optional[int] = None
        if s.ml_gate_enabled:
            try:
                artifact = storage.load_model_artifact("signal_quality_v1")
                if artifact:
                    ml_model = artifact["model"]
                    ml_model_version = artifact.get("version")
                    # A model from a past regime cannot safely approve a new
                    # entry. Keep exits available, but block new BUYs until a
                    # fresh artifact is available.
                    age_h = _model_age_hours(artifact.get("trained_at"))
                    if age_h is not None and age_h > s.ml_gate_max_model_age_hours:
                        if self._ml_logged_version != -2:
                            log.warning(
                                "[ML_GATE] model v%s is stale (%.1fh > %dh) — gate "
                                "blocks new BUYs until a fresher model trains",
                                ml_model_version, age_h, s.ml_gate_max_model_age_hours,
                            )
                            self._ml_logged_version = -2
                        ml_model = None
                        self._set_entry_safety_halt(
                            _ML_GATE_HALT_KEY,
                            f"model v{ml_model_version} is stale ({age_h:.1f}h)",
                        )
                    # Log once per distinct version so retrains are visible
                    # without spamming every tick.
                    elif ml_model_version != self._ml_logged_version:
                        metrics = artifact.get("metrics") or {}
                        log.info(
                            "[ML_GATE] model loaded: version=%s algo=%s trained=%s "
                            "samples=%s auc=%.3f threshold=%.2f",
                            ml_model_version,
                            artifact.get("algorithm"),
                            artifact.get("trained_at"),
                            metrics.get("samples"),
                            float(metrics.get("roc_auc", 0.0)),
                            s.ml_gate_threshold,
                        )
                        self._ml_logged_version = ml_model_version
                else:
                    if self._ml_logged_version != -1:
                        log.warning(
                            "[ML_GATE] enabled but no trained model found "
                            "(signal_quality_v1) — new BUYs blocked"
                        )
                        self._ml_logged_version = -1
                    self._set_entry_safety_halt(
                        _ML_GATE_HALT_KEY, "no trained signal_quality_v1 model"
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("ml gate model load failed: %s", exc)
                ml_model = None
                self._set_entry_safety_halt(_ML_GATE_HALT_KEY, f"model load failed: {exc}")
            else:
                if ml_model is not None:
                    self._clear_entry_safety_halt(_ML_GATE_HALT_KEY)
        # Per-tick gate telemetry (exposed via /metrics).
        gate_evaluated = 0
        gate_accepted = 0
        gate_gated = 0
        gate_proba_sum = 0.0
        entry_block_reason = self._entry_block_reason()
        if entry_block_reason:
            allow_buys = False
            log.critical("entry protection active: %s", entry_block_reason)
        buy_block_detail = (
            entry_block_reason if entry_block_reason else "new BUYs halted by circuit breaker"
        )
        buy_block_reason = (
            entry_block_reason.split(":", 1)[0]
            if entry_block_reason else "drawdown_circuit_breaker"
        )
        aggressive_mode, aggressive_reason = self._aggressive_mode_active()
        spread_cap = Decimal(
            str(
                getattr(s, "aggressive_max_spread_pct", 0.0025)
                if aggressive_mode else getattr(s, "rollback_max_spread_pct", getattr(s, "max_spread_pct", 0.0015))
            )
        )
        log.info("[AGGRESSIVE] %s spread_cap=%.4f%%", aggressive_reason, float(spread_cap) * 100)

        # Rank candidates by confidence (desc) so scarce cash and the
        # long-exposure cap are spent on the strongest signals first. Without
        # this, the loop consumed capital in the universe's order — which is
        # alphabetical — so it always filled the same early-alphabet coins and
        # starved stronger signals later in the list.
        ranked_signals = sorted(
            signals.items(), key=lambda kv: kv[1].confidence, reverse=True
        )
        for symbol, sig in ranked_signals:
            ml_proba: Optional[float] = None
            open_pos = next(
                (p for p in open_positions if p["symbol"] == symbol and p["mode"] == self.state.mode),
                None,
            )
            if sig.action == SignalAction.HOLD:
                _bump("action_hold", symbol, f"conf={sig.confidence:.2f}")
                continue
            if (
                sig.action == SignalAction.BUY
                and getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED)
                != EntryStatus.BUY_CONFIRMED
            ):
                status = getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED)
                status_value = getattr(status, "value", str(status))
                detail = f"entry_status={status_value}; BUY_CONFIRMED required"
                _set_filter(symbol, "entry_confirmation", False, detail, sig)
                _finish(
                    symbol, "entry_confirmation", detail, submitted=False, sig=sig
                )
                continue
            # A SELL of a coin we actually hold is an EXIT, not an entry. Exits
            # must never be blocked by the entry-oriented gates below: the
            # dynamic confidence bar is leaned UP in risk-off (which would make
            # it harder to sell exactly when we most want out), and the ML
            # quality gate is calibrated on entry win-rates. If the ensemble
            # says SELL and we hold the asset, let the sale through — worst case
            # we sit in cash, the safe/reversible direction on spot.
            is_exit = (
                sig.action == SignalAction.SELL
                and balances.get(symbol.removesuffix("USDT"), Decimal("0")) > 0
            )
            signal_min_conf = self._signal_min_confidence(sig.action)
            if sig.action == SignalAction.BUY:
                _set_filter(
                    symbol,
                    "signal_confidence",
                    sig.confidence >= signal_min_conf,
                    f"conf={sig.confidence:.3f} threshold={signal_min_conf:.3f}",
                    sig,
                )
            if sig.confidence < signal_min_conf and not is_exit:
                if sig.action == SignalAction.BUY:
                    _finish(
                        symbol,
                        "low_confidence",
                        f"{sig.action.value} conf={sig.confidence:.2f} < {signal_min_conf:.2f}",
                        submitted=False,
                        sig=sig,
                    )
                else:
                    _bump("low_confidence", symbol,
                          f"{sig.action.value} conf={sig.confidence:.2f} < {signal_min_conf:.2f}")
                log.info("[SIGNAL] SKIP %s %s conf=%.3f < %.2f (agents: %s)",
                         symbol, sig.action.value, sig.confidence, signal_min_conf,
                         ", ".join(sig.contributing_agents) or "none")
                continue
            current_price: Optional[Decimal] = None
            aggressive_exit_reason: Optional[str] = None
            if open_pos is not None:
                current_price = await self._price(symbol)
                entry_price = Decimal(str(open_pos.get("entry_price") or "0"))
                if entry_price > 0:
                    position_return_pct = (current_price - entry_price) / entry_price
                    aggressive_exit_reason = self._aggressive_exit_reason(sig, position_return_pct)
                    if aggressive_exit_reason is not None:
                        _set_filter(symbol, "aggressive_sell", True, aggressive_exit_reason, sig)
                        free = balances.get(symbol.removesuffix("USDT"), Decimal("0"))
                        tracked_qty = Decimal(str(open_pos.get("qty") or 0))
                        sell_qty = min(tracked_qty, free)
                        if tracked_qty > 0 and sell_qty > 0:
                            placed = await self._place_sell(symbol, sig, sell_qty)
                            if placed:
                                risk.clear_hwm(symbol)
                                risk.clear_tp1(symbol)
                                risk.clear_tp2(symbol)
                                self._clear_pyramid_adds_count(symbol)
                                _finish(symbol, "executed_sell", aggressive_exit_reason, submitted=True, sig=sig)
                            else:
                                _bump("filter_reject_sell", symbol)
                        else:
                            _bump("sell_no_balance", symbol)
                        continue
            # Record the candidate signal for ML training BEFORE the quality gate.
            # The gate filters EXECUTION, but must never censor LEARNING: if we
            # only recorded gate-approved signals, a model biased against one
            # side (e.g. all BUYs in a downtrend) would starve itself of that
            # side's outcomes and could never relearn — a permanent one-way lock.
            # Recording every confidence-qualifying signal keeps the learning
            # loop fed with counterfactual outcomes so the gate can self-correct.
            if sig.action in (SignalAction.BUY, SignalAction.SELL):
                await self._record_signal_event(symbol, sig)
            if ml_model is not None and not is_exit and sig.action in (SignalAction.BUY, SignalAction.SELL):
                ml_proba = await self._ml_win_proba(ml_model, symbol, sig)
                if ml_proba is None or not 0.0 <= ml_proba <= 1.0:
                    reason = (
                        "ML probability unavailable"
                        if ml_proba is None else f"invalid ML probability={ml_proba}"
                    )
                    self._set_entry_safety_halt(_ML_GATE_HALT_KEY, reason)
                    if sig.action == SignalAction.BUY:
                        _set_filter(symbol, "ml_gate", False, reason, sig)
                        _finish(symbol, "ml_gate_unavailable", reason, submitted=False, sig=sig)
                    else:
                        _bump("ml_gate_unavailable", symbol, reason)
                    continue
                else:
                    gate_threshold = self._ml_gate_threshold_for_confidence(
                        sig.confidence,
                        aggressive_mode,
                        sig.action,
                    )
                    gate_evaluated += 1
                    gate_proba_sum += ml_proba
                    if ml_proba < gate_threshold:
                        gate_gated += 1
                        log.info("[ML_GATE] SKIP %s %s proba=%.3f < %.2f",
                                 symbol, sig.action.value, ml_proba, gate_threshold)
                        if sig.action == SignalAction.BUY:
                            _set_filter(
                                symbol,
                                "ml_gate",
                                False,
                                f"proba={ml_proba:.3f} threshold={gate_threshold:.3f}",
                                sig,
                            )
                            _finish(
                                symbol,
                                "ml_gate",
                                f"{sig.action.value} proba={ml_proba:.2f} < {gate_threshold}",
                                submitted=False,
                                sig=sig,
                            )
                        else:
                            _bump("ml_gate", symbol,
                                  f"{sig.action.value} proba={ml_proba:.2f} < {gate_threshold}")
                        continue
                    gate_accepted += 1
                    log.info("[ML_GATE] PASS %s %s proba=%.3f >= %.2f",
                             symbol, sig.action.value, ml_proba, gate_threshold)
                    if sig.action == SignalAction.BUY:
                        _set_filter(
                            symbol,
                            "ml_gate",
                            True,
                            f"proba={ml_proba:.3f} threshold={gate_threshold:.3f}",
                            sig,
                        )
            if not filters.is_listed(symbol):
                if sig.action == SignalAction.BUY:
                    _set_filter(symbol, "listed", False, "symbol not trading on Binance.US", sig)
                    _finish(symbol, "not_listed", "symbol not trading on Binance.US", submitted=False, sig=sig)
                else:
                    _bump("not_listed", symbol)
                continue
            if sig.action == SignalAction.BUY:
                _set_filter(symbol, "listed", True, "symbol trading on Binance.US", sig)
            try:
                if sig.action == SignalAction.BUY:
                    pyramid_adds = self._pyramid_adds_count(symbol)
                    pyramid_threshold = 0.75
                    max_pyramid_adds = 2
                    is_pyramid = bool(
                        open_pos
                        and aggressive_mode
                        and sig.confidence >= pyramid_threshold
                        and pyramid_adds < max_pyramid_adds
                    )
                    if not allow_buys:
                        _set_filter(symbol, "drawdown_breaker", False, buy_block_detail, sig)
                        _finish(symbol, buy_block_reason, buy_block_detail, submitted=False, sig=sig)
                        continue
                    _set_filter(symbol, "drawdown_breaker", True, "circuit breaker allows BUY", sig)
                    # Defense-in-depth: the universe builder (get_symbols/
                    # _apply_blocklist) already excludes blocked_symbols from
                    # what agents ever see, but a hard re-check here means a
                    # blocked symbol can never receive a new entry regardless
                    # of which code path produced the signal.
                    blocked = tuple(b.upper() for b in getattr(s, "blocked_symbols", ()) or ())
                    if symbol.upper() in blocked:
                        _set_filter(symbol, "blocked_symbol", False, f"{symbol} is in blocked_symbols", sig)
                        _finish(symbol, "blocked_symbol", f"{symbol} is in blocked_symbols", submitted=False, sig=sig)
                        continue
                    _set_filter(symbol, "blocked_symbol", True, "not blocked", sig)
                    if symbol in held_symbols and not is_pyramid:
                        reason = "existing position already held"
                        if open_pos and aggressive_mode and sig.confidence >= pyramid_threshold and pyramid_adds >= max_pyramid_adds:
                            reason = f"pyramid limit reached ({pyramid_adds}/{max_pyramid_adds})"
                        _set_filter(symbol, "already_held", False, reason, sig)
                        _finish(symbol, "already_held", reason, submitted=False, sig=sig)
                        continue  # don't pyramid into existing position
                    if is_pyramid:
                        _set_filter(
                            symbol,
                            "already_held",
                            True,
                            (
                                f"pyramiding allowed conf={sig.confidence:.3f} >= {pyramid_threshold:.3f} "
                                f"add={pyramid_adds + 1}/{max_pyramid_adds}"
                            ),
                            sig,
                        )
                    else:
                        _set_filter(symbol, "already_held", True, "position not currently held", sig)
                    if self._on_cooldown(symbol, now, cooldown) and not is_pyramid:
                        _set_filter(symbol, "cooldown", False, f"cooldown={cooldown}", sig)
                        _finish(symbol, "cooldown", f"cooldown={cooldown}", submitted=False, sig=sig)
                        continue
                    _set_filter(
                        symbol,
                        "cooldown",
                        True,
                        ("cooldown bypassed for pyramid add" if is_pyramid else f"cooldown window clear ({cooldown})"),
                        sig,
                    )
                    # Extra, reason-specific cooldown after a stop-loss exit —
                    # don't let the bot immediately re-enter the exact setup
                    # that just lost money. Separate from the flat time cooldown
                    # above (which applies after any BUY, win or loss).
                    sl_cooldown, sl_why = self._stop_loss_cooldown_active(symbol)
                    if sl_cooldown and not is_pyramid:
                        _set_filter(symbol, "stop_loss_cooldown", False, sl_why, sig)
                        _finish(symbol, "stop_loss_cooldown", sl_why, submitted=False, sig=sig)
                        continue
                    _set_filter(symbol, "stop_loss_cooldown", True, "ok", sig)
                    entry_price = current_price if current_price is not None else await self._price(symbol)
                    current_position_notional = None
                    if open_pos is not None:
                        current_position_notional = Decimal(str(open_pos.get("qty") or "0")) * entry_price
                    entry_risk = risk_manager.evaluate_entry(
                        mode=self.state.mode,
                        total_equity_usdt=total_eq,
                        open_positions=open_count,
                        long_exposure_pct=long_exposure_pct,
                        entry_price=entry_price,
                        aggressive_mode=aggressive_mode,
                        is_pyramid=is_pyramid,
                        current_position_notional=current_position_notional,
                    )
                    _set_filter(symbol, "risk_manager", entry_risk.allow, entry_risk.reason, sig)
                    if not entry_risk.allow:
                        _finish(symbol, "risk_manager", entry_risk.reason, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, entry_risk.reason)
                        continue

                    atr_pct = await self._atr_pct(symbol)
                    per_trade_usdt = entry_risk.notional_usdt
                    eff_pct = float(per_trade_usdt / total_eq) if total_eq > 0 else 0.0
                    buy_plan = await self._buy_order_plan(symbol, per_trade_usdt)
                    buy_plan["atr_pct"] = atr_pct
                    buy_plan["effective_position_pct"] = eff_pct
                    buy_plan["usdt_free"] = usdt_free
                    _set_sizing(symbol, buy_plan, sig)
                    _set_filter(
                        symbol,
                        "min_notional",
                        bool(buy_plan["meets_min"]),
                        (
                            f"qty={buy_plan['rounded_qty']} notional={buy_plan['notional']} "
                            f"min_qty={buy_plan['min_qty']} min_notional={buy_plan['min_notional']}"
                        ),
                        sig,
                    )

                    # Pre-buy protective-stop feasibility (no-op unless the
                    # canary allowlist covers this symbol): refuse an entry we
                    # could not protect with an exchange-native backstop, rather
                    # than opening an unprotected position.
                    sw_stop = await self._software_stop_price(symbol, buy_plan["price"])
                    stop_feasible, stop_why = self._protective_stop_feasible(
                        symbol,
                        buy_plan["rounded_qty"],
                        buy_plan["price"],
                        "",
                        sw_stop,
                        buy_plan["min_notional"] or Decimal("0"),
                    )
                    _set_filter(symbol, "protective_stop_feasible", stop_feasible, stop_why, sig)
                    if not stop_feasible:
                        _finish(symbol, "protective_stop_feasible", stop_why, submitted=False, sig=sig)
                        log.warning("skip %s BUY: protective stop infeasible (%s)", symbol, stop_why)
                        continue

                    # Correlation / basket exposure cap — BTC/ETH/SOL/... tend to
                    # move together, so stacking several "independent" longs in
                    # the same basket is really one concentrated bet.
                    corr_ok, corr_why = await self._correlation_basket_gate(
                        symbol, per_trade_usdt, open_positions, total_eq
                    )
                    _set_filter(symbol, "correlation_gate", corr_ok, corr_why, sig)
                    if not corr_ok:
                        _finish(symbol, "correlation_gate", corr_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, corr_why)
                        continue

                    # Market-regime kill-switch — block ALL new longs while the
                    # broad market (BTC) is in a confirmed downtrend. Spot is
                    # long-only; walk-forward backtests show every sustained loss
                    # happens in BTC bear regimes, so sit in cash instead.
                    market_ok, market_why = await self._market_gate()
                    _set_filter(symbol, "market_regime", market_ok, market_why, sig)
                    if not market_ok:
                        _finish(symbol, "market_gate", market_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, market_why)
                        continue

                    breadth_ok, breadth_why = await self._breadth_gate()
                    _set_filter(symbol, "breadth", breadth_ok, breadth_why, sig)
                    if not breadth_ok:
                        _finish(symbol, "breadth_gate", breadth_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, breadth_why)
                        continue

                    # Sideways-tier stricter setup requirement: when BTC's scored
                    # regime is neutral (neither confirmed bull nor bear), only
                    # take the trade if the strategy's own quality score clears
                    # an extra bonus bar above the normal threshold.
                    regime_score = self._last_regime_score
                    _entry(symbol, sig)["btc_regime_score"] = regime_score
                    # Optional stricter mode: only enter in STRONG_BULL (score>=2).
                    if getattr(s, "require_strong_bull_regime", False) and regime_score < 2:
                        _set_filter(
                            symbol,
                            "strong_bull_regime",
                            False,
                            f"btc_regime_score={regime_score}<2 (strong-bull-only mode)",
                            sig,
                        )
                        _finish(
                            symbol,
                            "strong_bull_regime",
                            f"btc_regime_score={regime_score}<2 requires STRONG_BULL",
                            submitted=False,
                            sig=sig,
                        )
                        log.info(
                            "skip %s BUY: strong-bull-only mode (regime score %s<2)",
                            symbol, regime_score,
                        )
                        continue
                    if regime_score == 0:
                        bonus = int(getattr(s, "market_regime_sideways_score_bonus", 15))
                        required_score = int(getattr(s, "profitstream_score_threshold", 80)) + bonus
                        local_score = int(getattr(sig, "quality_score", 0) or 0)
                        sideways_ok = local_score >= required_score
                        _set_filter(
                            symbol,
                            "market_regime_sideways",
                            sideways_ok,
                            f"local_score={local_score} required>={required_score} (sideways BTC regime)",
                            sig,
                        )
                        if not sideways_ok:
                            _finish(
                                symbol,
                                "market_regime_sideways",
                                f"local_score={local_score}<{required_score} required in sideways BTC regime",
                                submitted=False,
                                sig=sig,
                            )
                            log.info(
                                "skip %s BUY: sideways regime needs stronger setup (score=%s<%s)",
                                symbol, local_score, required_score,
                            )
                            continue

                    # Long-term trend filter — don't buy an asset below its
                    # 200-EMA. Spot is long-only, so a downtrend long just feeds
                    # the stop-loss gate. Backtest-validated structural guard.
                    trend_ok, trend_why = await self._trend_gate(symbol)
                    trend_ok, trend_why, adjusted_quality_score = self._profitstream_trend_adjustment(
                        sig, trend_ok, trend_why
                    )
                    if adjusted_quality_score is not None:
                        trend_entry = _entry(symbol, sig)
                        trend_entry["trend_original_quality_score"] = int(
                            getattr(sig, "quality_score", 0) or 0
                        )
                        trend_entry["trend_adjusted_quality_score"] = adjusted_quality_score
                        if hasattr(sig, "model_copy"):
                            sig = sig.model_copy(update={"quality_score": adjusted_quality_score})
                    if not trend_ok and self._trend_gate_bypass_allowed(sig.confidence, ml_proba, aggressive_mode):
                        trend_ok = True
                        trend_why = f"bypassed conf={sig.confidence:.3f} ml_proba={ml_proba:.3f}"
                    _set_filter(symbol, "trend_gate", trend_ok, trend_why, sig)
                    if not trend_ok:
                        _finish(symbol, "trend_gate", trend_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, trend_why)
                        continue
                    # Enforce $10 minimum per trade
                    if per_trade_usdt < 10:
                        if usdt_free >= 10:
                            per_trade_usdt = Decimal("10")
                        else:
                            _set_filter(
                                symbol,
                                "cash_available",
                                False,
                                f"per_trade={per_trade_usdt:.4f} cash={usdt_free:.2f} eff={eff_pct:.4f}",
                                sig,
                            )
                            _finish(
                                symbol,
                                "insufficient_usdt",
                                f"per_trade={per_trade_usdt:.4f} cash={usdt_free:.2f} eff={eff_pct:.4f}",
                                submitted=False,
                                sig=sig,
                            )
                            continue
                    _set_filter(symbol, "cash_available", True, f"usdt_free={usdt_free}", sig)

                    # Derivatives context gate (funding too negative → skip long).
                    fund_ok, fund_why = await self._funding_gate(symbol)
                    _set_filter(symbol, "funding_gate", fund_ok, fund_why, sig)
                    if not fund_ok:
                        _finish(symbol, "funding_gate", fund_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, fund_why)
                        continue

                    # On-chain whale-flow gate (exchange inflow spike → skip long).
                    flow_ok, flow_why = await self._onchain_gate(symbol)
                    _set_filter(symbol, "onchain_gate", flow_ok, flow_why, sig)
                    if not flow_ok:
                        _finish(symbol, "onchain_gate", flow_why, submitted=False, sig=sig)
                        log.info("skip %s BUY: %s", symbol, flow_why)
                        continue

                    # Order-book liquidity gate (reject thin/wide books).
                    ob_ok, ob_why = await liquidity_gate(
                        symbol, SignalAction.BUY, per_trade_usdt, max_spread_pct=spread_cap
                    )
                    _set_filter(symbol, "orderbook_gate", ob_ok, ob_why, sig)
                    if not ob_ok:
                        retry_scheduled = False
                        if aggressive_mode and getattr(s, "orderbook_retry_enabled", True):
                            task_key = (symbol, sig.action.value)
                            if task_key not in self._orderbook_retry_tasks:
                                self._orderbook_retry_tasks[task_key] = asyncio.create_task(
                                    self._retry_orderbook_recheck(
                                        symbol=symbol,
                                        sig=sig,
                                        per_trade_usdt=per_trade_usdt,
                                        attempt=1,
                                        aggressive_mode=aggressive_mode,
                                        spread_cap=spread_cap,
                                    ), context=Context(),
                                )
                                retry_scheduled = True
                        detail = ob_why if not retry_scheduled else f"{ob_why}; retry_scheduled=60s x{int(getattr(s, 'orderbook_retry_attempts', 3))}"
                        _finish(symbol, "orderbook_gate", detail, submitted=False, sig=sig)
                        log.info("skip %s BUY: order book %s", symbol, ob_why)
                        continue

                    placed = await self._place_buy(symbol, sig, per_trade_usdt)
                    if not placed:
                        _finish(symbol, "filter_reject_buy", "exchange filters rejected computed qty", submitted=False, sig=sig)
                        continue
                    risk.clear_hwm(symbol)
                    risk.clear_tp1(symbol)
                    risk.clear_tp2(symbol)
                    self.state.cooldowns[symbol] = now.isoformat()
                    if not is_pyramid:
                        open_count += 1
                        held_symbols.add(symbol)
                        self._clear_pyramid_adds_count(symbol)
                    else:
                        self._set_pyramid_adds_count(symbol, pyramid_adds + 1)
                    _finish(
                        symbol,
                        ("executed_pyramid_buy" if is_pyramid else "executed_buy"),
                        (
                            f"submitted qty={buy_plan['rounded_qty']} notional={buy_plan['notional']} "
                            f"price={buy_plan['price']}"
                        ),
                        submitted=True,
                        sig=sig,
                    )
                    # Approximate exposure update so subsequent BUYs see the new total.
                    long_exposure_pct = min(
                        1.0,
                        long_exposure_pct + float(per_trade_usdt / total_eq) if total_eq > 0 else 0,
                    )
                elif sig.action == SignalAction.SELL:
                    base = symbol.removesuffix("USDT")
                    free = balances.get(base, Decimal("0"))
                    tracked_qty = Decimal(str(open_pos.get("qty") or 0)) if open_pos else Decimal("0")
                    sell_qty = min(tracked_qty, free)
                    # SAFETY: normal strategy SELLs may only reduce a tracked position.
                    if tracked_qty > 0 and sell_qty > 0:
                        placed = await self._place_sell(symbol, sig, sell_qty)
                        if placed:
                            skip_counter["executed_sell"] += 1
                            risk.clear_hwm(symbol)
                            risk.clear_tp1(symbol)
                            risk.clear_tp2(symbol)
                            self._clear_pyramid_adds_count(symbol)
                        else:
                            _bump("filter_reject_sell", symbol)
                    else:
                        _bump(
                            "sell_no_position" if tracked_qty <= 0 else "sell_no_balance",
                            symbol,
                            f"tracked={tracked_qty} free={free}",
                        )
            except Exception as exc:  # noqa: BLE001
                self.state.last_error = f"{symbol}: {exc}"
                from app.trading.execution_context import record_error
                record_error("signal_execution", exc)
                log.warning("execute failed %s: %s", symbol, exc)
                _bump("exception", symbol, str(exc))
        self._persist_skip_stats(skip_counter, tick_debug, total=len(signals))
        if s.ml_gate_enabled:
            self._persist_gate_stats(
                evaluated=gate_evaluated,
                accepted=gate_accepted,
                gated=gate_gated,
                proba_sum=gate_proba_sum,
                threshold=s.ml_gate_threshold,
                model_version=ml_model_version,
            )

    async def _ml_win_proba(self, model, symbol: str, sig) -> Optional[float]:
        """Predicted win-probability for a signal from the learned quality model.

        Feature order MUST match `_rows_to_xy` in app/regime/trainer.py:
        [confidence, atr_pct, rsi_14, ema_gap_pct, agent_count, tf_weight, action].
        Returns None if features can't be built (caller treats None as no opinion).
        """
        try:
            import numpy as np
            atr_pct, rsi_14, ema_gap_pct = await self._feature_snapshot(symbol)
            tf = getattr(sig.timeframe, "value", Timeframe.D1.value)
            tf_weight = {"1h": 1.0, "4h": 1.5, "1d": 2.5, "1w": 4.0}.get(tf, 1.0)
            features = np.asarray([[
                float(sig.confidence),
                float(atr_pct if atr_pct is not None else 0.0),
                float(rsi_14 if rsi_14 is not None else 50.0),
                float(ema_gap_pct if ema_gap_pct is not None else 0.0),
                float(len(getattr(sig, "contributing_agents", ()) or ())),
                tf_weight,
                1.0 if sig.action == SignalAction.BUY else 0.0,
            ]], dtype=float)
            return float(model.predict_proba(features)[0, 1])
        except Exception as exc:  # noqa: BLE001
            log.debug("ml gate proba failed for %s: %s", symbol, exc)
            return None

    async def _record_signal_event(self, symbol: str, sig) -> None:
        """Best-effort feature snapshot used by the offline trainer."""
        s = get_settings()
        if not s.ml_learning_enabled:
            return
        try:
            price = await self._price(symbol)
            atr_pct, rsi_14, ema_gap_pct = await self._feature_snapshot(symbol)
            storage.record_signal_event(
                mode=self.state.mode,
                symbol=symbol,
                timeframe=getattr(sig.timeframe, "value", Timeframe.D1.value),
                action=sig.action.value,
                confidence=float(sig.confidence),
                entry_price=price,
                atr_pct=atr_pct,
                rsi_14=rsi_14,
                ema_gap_pct=ema_gap_pct,
                agent_count=len(getattr(sig, "contributing_agents", ()) or ()),
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("signal event capture failed %s: %s", symbol, exc)

    def _persist_gate_stats(
        self,
        *,
        evaluated: int,
        accepted: int,
        gated: int,
        proba_sum: float,
        threshold: float,
        model_version: Optional[int],
    ) -> None:
        """Accumulate ML-gate telemetry for the /metrics endpoint."""
        try:
            prev = storage.kv_get(_ML_GATE_STATS_KEY) or {}
            cum = prev.get("cumulative", {}) if isinstance(prev, dict) else {}
            cum = {
                "evaluated": int(cum.get("evaluated", 0)) + evaluated,
                "accepted": int(cum.get("accepted", 0)) + accepted,
                "gated": int(cum.get("gated", 0)) + gated,
                "proba_sum": float(cum.get("proba_sum", 0.0)) + proba_sum,
            }
            last = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "evaluated": evaluated,
                "accepted": accepted,
                "gated": gated,
                "avg_proba": (proba_sum / evaluated) if evaluated else None,
            }
            storage.kv_set(_ML_GATE_STATS_KEY, {
                "threshold": threshold,
                "model_version": model_version,
                "cumulative": cum,
                "last_tick": last,
            })
        except Exception as exc:  # noqa: BLE001
            log.debug("gate-stats persist failed: %s", exc)

    def _on_cooldown(self, symbol: str, now: datetime, cooldown: timedelta) -> bool:
        ts = self.state.cooldowns.get(symbol)
        if not ts:
            return False
        last = _parse_dt(ts)
        if not last:
            return False
        return (now - last) < cooldown

    def _stop_loss_cooldown_active(self, symbol: str) -> tuple[bool, str]:
        """Longer, reason-specific cooldown after a stop-loss exit.

        Distinct from the flat `buy_cooldown_minutes` (which applies after any
        BUY fill regardless of outcome): this specifically blocks immediately
        re-entering a symbol that JUST stopped out, so the bot can't repeatedly
        lose money re-buying the same failed setup. Only the symbol's most
        recent closed trade matters — a win since then clears this cooldown.
        """
        s = get_settings()
        minutes = int(getattr(s, "stop_loss_cooldown_minutes", 60))
        if minutes <= 0:
            return False, "ok"
        trades = [
            t for t in storage.closed_trades(limit=10)
            if t.get("symbol") == symbol and t.get("mode") == self.state.mode
        ]
        if not trades:
            return False, "ok"
        last = trades[0]  # closed_trades() is ORDER BY id DESC — most recent first
        if last.get("exit_reason") != "stop_loss":
            return False, "ok"
        exit_ts = _parse_dt(last.get("exit_ts"))
        if exit_ts is None:
            return False, "ok"
        if exit_ts.tzinfo is None:
            exit_ts = exit_ts.replace(tzinfo=timezone.utc)
        resume_at = exit_ts + timedelta(minutes=minutes)
        now = datetime.now(timezone.utc)
        if now < resume_at:
            return True, f"stop_loss_cooldown active until {resume_at.isoformat()}"
        return False, "ok"

    async def _correlation_basket_gate(
        self,
        symbol: str,
        proposed_notional: Decimal,
        open_positions: list[dict],
        total_eq: Decimal,
    ) -> tuple[bool, str]:
        """Cap combined exposure to a basket of correlated symbols.

        BTC/ETH/SOL/... tend to move together, so several "independent" longs
        in the same basket are really one concentrated bet. Disabled checks or
        symbols outside configured groups allow the trade; unavailable equity
        or position pricing rejects it because concentration cannot be verified.
        """
        s = get_settings()
        if not getattr(s, "correlation_gate_enabled", True):
            return True, "correlation_gate_disabled"
        group = next(
            (g for g in getattr(s, "correlated_symbol_groups", ()) if symbol in g),
            None,
        )
        if group is None:
            return True, "not_in_correlated_group"
        try:
            if self.state.mode == "live":
                total_eq = financial_decimal(total_eq, "correlation equity", positive=True)
                proposed_notional = financial_decimal(proposed_notional, "proposed notional", positive=True)
            elif total_eq <= 0:
                return False, "correlation_no_equity_data"
        except ValueError as exc:
            return False, f"correlation_unavailable:{exc}"

        basket_notional = proposed_notional
        for pos in open_positions:
            if pos.get("symbol") not in group or pos.get("symbol") == symbol:
                continue
            try:
                qty = (
                    live_position_values(pos)[0] if self.state.mode == "live"
                    else Decimal(str(pos.get("qty") or "0"))
                )
                price = await self._price(pos["symbol"])
                if self.state.mode == "live":
                    price = financial_decimal(price, "correlation price", positive=True)
                basket_notional += qty * price
                if self.state.mode == "live":
                    financial_decimal(basket_notional, "correlation exposure", positive=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("[CORRELATION] price lookup failed for %s: %s", pos.get("symbol"), exc)
                return False, f"correlation_unavailable:{exc}"

        cap_pct = float(getattr(s, "max_correlated_exposure_pct", 0.35))
        basket_pct = float(basket_notional / total_eq)
        if basket_pct > cap_pct:
            return False, f"correlated_basket_exposure={basket_pct:.1%}>{cap_pct:.0%} group={group}"
        return True, f"correlated_basket_exposure={basket_pct:.1%}<={cap_pct:.0%}"

    def _pyramid_adds_key(self, symbol: str) -> str:
        return f"pyramid_adds:{self.state.mode}:{symbol}"

    def _pyramid_adds_count(self, symbol: str) -> int:
        return int(storage.kv_get(self._pyramid_adds_key(symbol), 0) or 0)

    def _set_pyramid_adds_count(self, symbol: str, count: int) -> None:
        storage.kv_set(self._pyramid_adds_key(symbol), max(0, int(count)))

    def _clear_pyramid_adds_count(self, symbol: str) -> None:
        self._set_pyramid_adds_count(symbol, 0)

    def _aggressive_mode_active(self) -> tuple[bool, str]:
        s = get_settings()
        if not getattr(s, "aggressive_mode_enabled", True):
            return False, "disabled"
        min_trades = int(getattr(s, "aggressive_rollback_min_trades", 30))
        min_win_rate = float(getattr(s, "aggressive_rollback_min_win_rate", 0.50))
        if getattr(s, "win_rate_position_level", True):
            # Group partial-exit rows into positions so a winner that scaled out
            # in several TP1/TP2/trailing legs counts once, not several times.
            units = storage.closed_positions(limit=min_trades, mode=self.state.mode)
        else:
            units = [
                t for t in storage.closed_trades(limit=min_trades)
                if t.get("mode") == self.state.mode
            ]
        if len(units) < min_trades:
            return True, f"warmup:{len(units)}/{min_trades}"
        wins = sum(1 for t in units if Decimal(str(t.get("pnl", 0))) > 0)
        win_rate = wins / len(units) if units else 0.0
        if win_rate < min_win_rate:
            return False, f"rollback:win_rate={win_rate:.2f}<{min_win_rate:.2f}"
        return True, f"active:win_rate={win_rate:.2f}"

    def _ml_gate_threshold_for_confidence(
        self,
        confidence: float,
        aggressive_mode: bool,
        action: SignalAction | str | None = None,
    ) -> float:
        del confidence, aggressive_mode
        action_value = getattr(action, "value", action)
        if action_value == SignalAction.BUY.value:
            return 0.40
        if action_value == SignalAction.SELL.value:
            return 0.50
        return 0.50

    def _signal_min_confidence(self, action: SignalAction | str) -> float:
        action_value = getattr(action, "value", action)
        if action_value == SignalAction.BUY.value:
            return 0.40
        if action_value == SignalAction.SELL.value:
            return 0.40
        return 0.40

    def _aggressive_exit_reason(
        self,
        sig,
        position_return_pct: Decimal,
    ) -> Optional[str]:
        # Off by default: the live strategy returns HOLD for held coins (and the
        # mean-reversion exit is disabled), so no qualifying signal reaches this
        # path and exits are the risk ladder alone. Gated so config matches
        # behaviour; enable via AGGRESSIVE_SIGNAL_EXIT_ENABLED to restore it.
        if not getattr(get_settings(), "aggressive_signal_exit_enabled", False):
            return None
        if sig.action == SignalAction.SELL and sig.confidence >= 0.70:
            return f"sell confidence={sig.confidence:.2f} >= 0.70"
        if position_return_pct >= Decimal("0.03"):
            return f"profit={float(position_return_pct) * 100:.2f}% >= 3.00%"
        if position_return_pct <= Decimal("-0.05"):
            return f"loss={float(position_return_pct) * 100:.2f}% <= -5.00%"
        return None

    def _trend_gate_bypass_allowed(
        self,
        confidence: float,
        ml_proba: Optional[float],
        aggressive_mode: bool,
    ) -> bool:
        s = get_settings()
        if not getattr(s, "trend_gate_bypass_enabled", False):
            return False
        if not aggressive_mode or ml_proba is None:
            return False
        return (
            confidence > float(getattr(s, "trend_gate_bypass_confidence", 0.85))
            and ml_proba > float(getattr(s, "trend_gate_bypass_ml_proba", 0.55))
        )

    def _profitstream_trend_adjustment(
        self,
        sig,
        trend_ok: bool,
        trend_why: str,
    ) -> tuple[bool, str, Optional[int]]:
        if trend_ok:
            return True, trend_why, None
        if not getattr(get_settings(), "profitstream_trend_soft_penalty", False):
            return False, trend_why, None
        agents = set(getattr(sig, "contributing_agents", ()) or ())
        if getattr(sig, "agent", "") != "profitstream_strategy" and "profitstream_strategy" not in agents:
            return False, trend_why, None
        quality_score = int(getattr(sig, "quality_score", 0) or 0)
        if trend_why == "trend_no_data" or trend_why.startswith("trend_unavailable:"):
            return False, trend_why, None
        adjusted_score = max(0, quality_score - 10)
        return (
            True,
            f"soft_penalty quality_score={quality_score}->{adjusted_score}; {trend_why}",
            adjusted_score,
        )

    async def _retry_orderbook_recheck(
        self,
        *,
        symbol: str,
        sig,
        per_trade_usdt: Decimal,
        attempt: int,
        aggressive_mode: bool,
        spread_cap: Decimal,
    ) -> None:
        s = get_settings()
        task_key = (symbol, sig.action.value)
        try:
            await asyncio.sleep(int(getattr(s, "orderbook_retry_delay_seconds", 60)))
            if not self.state.running or sig.action != SignalAction.BUY:
                return

            snap = await portfolio_snapshot(mode=self.state.mode)
            if self.state.mode == "live":
                validate_live_snapshot(snap)
            balance_source = snap.get("free_balances") or snap.get("all_balances") or {}
            balances: dict[str, Decimal] = {
                asset: Decimal(str(qty)) for asset, qty in balance_source.items()
            }
            open_positions = [
                p for p in storage.all_positions() if p["mode"] == self.state.mode
            ]
            open_count, held_symbols = await self._count_non_dust_positions(
                open_positions=open_positions,
                balances=balance_map(snap["all_balances"], "total balances") if self.state.mode == "live" else balances,
            )
            if symbol in held_symbols:
                return

            halt = self._entry_block_reason()
            if halt:
                log.info("[OB_RETRY] %s attempt=%d skipped: entry halted (%s)", symbol, attempt, halt)
                return
            if symbol.upper() in {b.upper() for b in (getattr(s, "blocked_symbols", ()) or ())}:
                return
            if self._on_cooldown(symbol, datetime.now(timezone.utc), timedelta(minutes=s.buy_cooldown_minutes)):
                return
            if await self._check_circuit_breaker():
                log.info("[OB_RETRY] %s attempt=%d skipped: drawdown breaker", symbol, attempt)
                return
            market_ok, market_why = await self._market_gate()
            if not market_ok:
                log.info("[OB_RETRY] %s attempt=%d skipped: %s", symbol, attempt, market_why)
                return
            breadth_ok, breadth_why = await self._breadth_gate()
            if not breadth_ok:
                log.info("[OB_RETRY] %s attempt=%d skipped: %s", symbol, attempt, breadth_why)
                return
            if self._last_regime_score == 0:
                required = int(getattr(s, "profitstream_score_threshold", 80)) + int(
                    getattr(s, "market_regime_sideways_score_bonus", 15)
                )
                if int(getattr(sig, "quality_score", 0) or 0) < required:
                    return
            trend_ok, trend_why = await self._trend_gate(symbol)
            trend_ok, trend_why, _adjusted = self._profitstream_trend_adjustment(
                sig, trend_ok, trend_why
            )
            if not trend_ok and self._trend_gate_bypass_allowed(
                sig.confidence, None, aggressive_mode
            ):
                trend_ok = True
            if not trend_ok:
                log.info("[OB_RETRY] %s attempt=%d skipped: %s", symbol, attempt, trend_why)
                return

            usdt_free = Decimal(str(snap["usdt_cash"]))
            total_eq = Decimal(str(snap["total_usdt"]))
            long_exposure_pct = float(
                (total_eq - usdt_free) / total_eq if total_eq > 0 else Decimal("0")
            )
            entry_price = await self._price(symbol)
            entry_risk = RiskManager().evaluate_entry(
                mode=self.state.mode,
                total_equity_usdt=total_eq,
                open_positions=open_count,
                long_exposure_pct=long_exposure_pct,
                entry_price=entry_price,
                aggressive_mode=aggressive_mode,
            )
            if not entry_risk.allow:
                log.info("[OB_RETRY] %s attempt=%d skipped: %s", symbol, attempt, entry_risk.reason)
                return

            retry_notional = min(per_trade_usdt, usdt_free, entry_risk.notional_usdt)
            if retry_notional <= 0:
                return
            ob_ok, ob_why = await liquidity_gate(
                symbol,
                SignalAction.BUY,
                retry_notional,
                max_spread_pct=spread_cap,
            )
            if not ob_ok:
                log.info("[OB_RETRY] %s attempt=%d blocked: %s", symbol, attempt, ob_why)
                if getattr(s, "orderbook_retry_enabled", True) and attempt < int(getattr(s, "orderbook_retry_attempts", 3)):
                    next_task = asyncio.create_task(
                        self._retry_orderbook_recheck(
                            symbol=symbol,
                            sig=sig,
                            per_trade_usdt=retry_notional,
                            attempt=attempt + 1,
                            aggressive_mode=aggressive_mode,
                            spread_cap=spread_cap,
                        ), context=Context(),
                    )
                    self._orderbook_retry_tasks[task_key] = next_task
                return

            await self.tick(source="orderbook_retry")
        except Exception as exc:  # noqa: BLE001
            log.warning("[OB_RETRY] %s attempt=%d failed: %s", symbol, attempt, exc)
        finally:
            task = self._orderbook_retry_tasks.get(task_key)
            if task is asyncio.current_task():
                self._orderbook_retry_tasks.pop(task_key, None)

    async def _count_non_dust_positions(
        self,
        *,
        open_positions: list[dict],
        balances: dict[str, Decimal],
    ) -> tuple[int, set[str]]:
        """Return (count, symbols) of open positions that are not dust.

        Dust (below LOT_SIZE/MIN_NOTIONAL) should not consume a position slot.
        """
        non_dust_symbols: set[str] = set()
        price_cache: dict[str, Decimal] = {}

        for pos in open_positions:
            symbol = str(pos.get("symbol") or "")
            if self.state.mode == "live":
                book_qty, _entry = live_position_values(pos)
                base = symbol.removesuffix("USDT")
                if base not in balances:
                    raise ValueError(f"missing balance for live position {symbol}")
                qty = financial_decimal(balances[base], f"{symbol} balance")
                if qty == 0:
                    raise ValueError(f"zero balance for live position {symbol}")
            else:
                book_qty = Decimal(str(pos.get("qty") or "0"))
                base = symbol.removesuffix("USDT")
                qty = balances.get(base, book_qty)
            if not symbol:
                continue
            if qty <= 0:
                continue

            if symbol not in price_cache:
                try:
                    price_cache[symbol] = await self._price(symbol)
                except Exception as exc:  # noqa: BLE001
                    if self.state.mode == "live":
                        raise ValueError(f"position price unavailable for {symbol}") from exc
                    log.debug("non-dust price fetch failed for %s: %s", symbol, exc)
                    try:
                        entry = Decimal(str(pos.get("entry_price") or "0"))
                    except Exception as e:  # noqa: BLE001
                        log.exception("Trade execution failure: %s", e)
                        entry = Decimal("0")
                    if entry <= 0:
                        continue
                    price_cache[symbol] = entry

            price = price_cache[symbol]
            if self.state.mode == "live":
                price = financial_decimal(price, f"{symbol} price", positive=True)
                financial_decimal(qty * price, f"{symbol} value", positive=True)
            rounded = filters.round_qty(symbol, qty)
            if rounded <= 0:
                continue
            if not filters.meets_min(symbol, rounded, price):
                continue
            non_dust_symbols.add(symbol)

        return len(non_dust_symbols), non_dust_symbols

    def _persist_skip_stats(
        self,
        counter: Counter,
        tick_debug: dict,
        *,
        total: int,
    ) -> None:
        """Persist per-tick reason breakdown so /diagnose and operators can see why."""
        self._tick_debug = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "total_signals": total,
            "by_reason": dict(counter),
            "per_symbol": tick_debug,
        }
        try:
            storage.kv_set(_SKIP_STATS_KEY, dict(counter))
            storage.kv_set(_LAST_TICK_DEBUG_KEY, self._tick_debug)
        except Exception as exc:  # noqa: BLE001
            log.debug("skip-stats persist failed: %s", exc)
        if counter:
            log.info(
                "autopilot tick result: signals=%d %s",
                total,
                ", ".join(f"{k}={v}" for k, v in counter.most_common()),
            )

    async def _atr_pct(self, symbol: str) -> Optional[float]:
        """Best-effort ATR% from cached daily OHLCV. None on any failure."""
        try:
            from app.config import Timeframe
            from app.data import OHLCVRepository
            from app.ta import add_indicators
            df = await OHLCVRepository().get(symbol, Timeframe.D1, refresh=False)
            df = add_indicators(df).dropna()
            if df.empty:
                return None
            last = df.iloc[-1]
            close = float(last["close"])
            atr = float(last["atr_14"])
            return (atr / close) if close > 0 else None
        except Exception as exc:  # noqa: BLE001
            log.debug("atr_pct fetch failed for %s: %s", symbol, exc)
            return None

    async def _feature_snapshot(self, symbol: str) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """Daily feature slice aligned with the signal timestamp."""
        try:
            from app.data import OHLCVRepository
            from app.ta import add_indicators

            df = await OHLCVRepository().get(symbol, Timeframe.D1, refresh=False)
            df = add_indicators(df).dropna()
            if df.empty:
                return None, None, None
            last = df.iloc[-1]
            close = float(last["close"])
            atr = float(last["atr_14"])
            ema20 = float(last["ema_20"])
            ema50 = float(last["ema_50"])
            atr_pct = (atr / close) if close > 0 else None
            ema_gap_pct = ((ema20 - ema50) / close) if close > 0 else None
            return atr_pct, float(last["rsi_14"]), ema_gap_pct
        except Exception as exc:  # noqa: BLE001
            log.debug("feature snapshot failed for %s: %s", symbol, exc)
            return None, None, None

    async def _price(self, symbol: str) -> Decimal:
        # Prefer the live websocket last-price when it's fresh; this avoids
        # pricing fills against a candle close that can be up to ~15 min old.
        # Falls back to REST (paper uses the public ticker) on any miss.
        if get_settings().live_price_enabled:
            live = live_prices.get_fresh(symbol)
            if live is not None:
                if self.state.mode == "live":
                    return financial_decimal(live, f"{symbol} price", positive=True)
                if live > 0:
                    return live
        if self.state.mode == "paper":
            return await paper_exchange.ticker_price(symbol)
        return financial_decimal(
            await BinanceUSClient().ticker_price(symbol), f"{symbol} price", positive=True
        )

    async def _funding_gate(self, symbol: str) -> tuple[bool, str]:
        """Veto new longs when perp funding is deeply negative (crowded short).

        Also records OI-vs-price trend confirmation (informational, non-blocking).
        Disabled checks allow the trade; enabled checks fail closed if their
        data cannot be verified.
        """
        s = get_settings()
        if not s.derivatives_data_enabled:
            return True, "deriv_disabled"
        try:
            ctx = await derivatives.context(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("[DERIV] %s context failed (%s) — rejecting", symbol, exc)
            return False, f"deriv_unavailable:{exc}"
        if ctx is None:
            return False, "deriv_none"

        # OI trend confirmation: rising OI + rising price = fresh-money trend.
        try:
            await self._log_oi_trend(symbol, ctx)
        except Exception as exc:  # noqa: BLE001
            log.debug("[DERIV] %s OI trend log failed: %s", symbol, exc)

        if ctx.funding_rate is not None and ctx.funding_rate < s.funding_min_pct:
            return False, (
                f"funding {ctx.funding_rate:.4%} < {s.funding_min_pct:.4%} (crowded short)"
            )
        return True, f"funding={ctx.funding_rate}"

    async def _log_oi_trend(self, symbol: str, ctx) -> None:
        """Compare current OI/price to the last snapshot and log trend confirmation."""
        if ctx.open_interest is None:
            return
        key = "deriv_oi_last"
        store = storage.kv_get(key) or {}
        prev = store.get(symbol) if isinstance(store, dict) else None
        try:
            price_now = float(await self._price(symbol))
        except Exception as e:  # noqa: BLE001
            log.exception("Trade execution failure: %s", e)
            price_now = None
        if prev and price_now is not None:
            d_oi = ctx.open_interest - float(prev.get("oi", 0.0))
            d_px = price_now - float(prev.get("price", 0.0))
            if d_oi > 0 and d_px > 0:
                log.info("[DERIV] %s trend CONFIRM: OI+ price+ (fresh money long)", symbol)
            elif d_oi < 0 and d_px > 0:
                log.info("[DERIV] %s price+ on OI- (short-covering, weaker)", symbol)
        if isinstance(store, dict):
            store[symbol] = {"oi": ctx.open_interest, "price": price_now or 0.0}
            storage.kv_set(key, store)

    async def _trend_gate(self, symbol: str) -> tuple[bool, str]:
        """Veto new longs when price is below its long-term trend (200-EMA).

        Binance.US spot is long-only, so buying an asset that is trending down
        only feeds the stop-loss/take-profit gate and churns fees. Require the
        latest daily close to be at or above the 200-EMA.
        Disabled checks allow the trade; enabled checks fail closed when daily
        trend data cannot be verified.
        """
        s = get_settings()
        if not s.trend_filter_enabled:
            return True, "trend_disabled"
        try:
            from app.data import OHLCVRepository
            from app.ta import add_indicators

            df = await OHLCVRepository().get(symbol, Timeframe.D1, refresh=False)
            df = add_indicators(df).dropna()
            if df.empty or "ema_200" not in df.columns:
                return False, "trend_no_data"
            last = df.iloc[-1]
            close = float(last["close"])
            ema200 = float(last["ema_200"])
            if ema200 <= 0:
                return False, "trend_no_data"
            if close < ema200:
                return False, f"close {close:.6g} < ema200 {ema200:.6g} (downtrend)"
            return True, f"close>={ema200:.6g}"
        except Exception as exc:  # noqa: BLE001
            log.warning("[TREND] %s gate failed (%s) — rejecting", symbol, exc)
            return False, f"trend_unavailable:{exc}"

    async def _market_gate(self) -> tuple[bool, str]:
        """Portfolio-wide kill-switch: block new longs in a BTC downtrend.

        Uses the multi-factor scored regime (app/regime/btc_regime.py, -2..+2)
        rather than a single EMA cross. BULL/STRONG_BULL (score>=1) allows
        entries; BEAR/STRONG_BEAR (score<=-1) blocks ALL new longs — spot is
        long-only, so there is no edge to take there and no walk-forward-
        validated reversal setup exists to justify a bypass. SIDEWAYS
        (score==0) still returns allowed=True here; `_execute` additionally
        requires a higher-quality local setup in that tier (see
        `market_regime_sideways_score_bonus`) via `self._last_regime_score`.
        The verdict is identical for every symbol in a tick, so it is cached
        briefly to avoid refetching BTC per candidate.
        FAIL-CLOSED: if the gate is enabled but BTC regime data can't be
        computed (fetch error, empty/short history), NEW entries are blocked —
        the bot must not open a position while it cannot verify the broad
        market isn't in a downtrend; missing a trade is always safer than
        buying blind. Explicitly disabling the gate
        (`market_regime_gate_enabled=False`) is the only way to skip this
        check entirely.
        """
        s = get_settings()
        if not getattr(s, "market_regime_gate_enabled", True):
            self._last_regime_score = 2
            return True, "market_gate_disabled"
        cache = self._market_regime_cache
        if cache is not None and (asyncio.get_event_loop().time() - cache[2]) < 300.0:
            self._last_regime_score = cache[3] if len(cache) > 3 else 2
            return cache[0], cache[1]
        allowed, reason, score = False, "market_no_data", -1
        try:
            from app.data.daily import load_daily_snapshot
            from app.regime.btc_regime import compute_btc_regime_score

            df = await load_daily_snapshot("BTCUSDT")
            if not df.empty and {"ema_50", "ema_200"} <= set(df.columns):
                result = compute_btc_regime_score(df)
                score = result.score
                if score <= -1:
                    allowed = False
                    reason = f"BTC regime {result.label} score={score} risk-off ({result.detail})"
                else:
                    allowed = True
                    reason = f"BTC regime {result.label} score={score} risk-on ({result.detail})"
            else:
                log.warning("[MARKET] BTC regime data unavailable/insufficient — blocking new entries (fail-closed)")
        except Exception as exc:  # noqa: BLE001
            log.warning("[MARKET] regime gate failed (%s) — blocking new entries (fail-closed)", exc)
            reason = f"market_unavailable:{exc}"
            score = -1
        self._market_regime_cache = (allowed, reason, asyncio.get_event_loop().time(), score)
        self._last_regime_score = score
        return allowed, reason

    async def _breadth_gate(self) -> tuple[bool, str]:
        """Block new longs when too few tradable alts are above their EMA."""
        s = get_settings()
        if not getattr(s, "breadth_gate_enabled", False):
            return True, "breadth_gate_disabled"
        now = asyncio.get_running_loop().time()
        cache = getattr(self, "_breadth_cache", None)
        if cache is not None and (now - cache[2]) < 300.0:
            return cache[0], cache[1]

        allowed, reason = False, "breadth_no_data"
        try:
            from app.data import load_daily_snapshot
            from app.exchange.symbol_source import get_symbols

            symbols = sorted({str(symbol).upper() for symbol in await get_symbols()
                              if str(symbol).upper().endswith("USDT")
                              and str(symbol).upper() != "BTCUSDT"})
            total = len(symbols)
            minimum = int(s.breadth_min_symbols)
            if total < minimum:
                reason = f"breadth_insufficient_symbols:{total}<{minimum}"
            else:
                column = f"ema_{int(s.breadth_ema_span)}"
                above = observed = 0
                for symbol in symbols:
                    try:
                        frame = await load_daily_snapshot(symbol)
                    except Exception:  # noqa: BLE001
                        continue
                    if frame.empty or column not in frame.columns:
                        continue
                    observed += 1
                    if float(frame.iloc[-1]["close"]) > float(frame.iloc[-1][column]):
                        above += 1
                if observed != total:
                    reason = f"breadth_incomplete_coverage:{observed}/{total}"
                elif observed < minimum:
                    reason = f"breadth_insufficient_symbols:{observed}<{minimum}"
                else:
                    fraction = above / observed
                    allowed = fraction >= float(s.breadth_min_fraction)
                    reason = (
                        f"breadth {above}/{observed}={fraction:.0%} above EMA{int(s.breadth_ema_span)} "
                        f"({'≥' if allowed else '<'} {float(s.breadth_min_fraction):.0%})"
                    )
        except Exception as exc:  # noqa: BLE001
            reason = f"breadth_unavailable:{exc}"

        self._breadth_cache = (allowed, reason, now)
        return allowed, reason

    async def _onchain_gate(self, symbol: str) -> tuple[bool, str]:
        """Veto new longs on an exchange-inflow spike (coins moving in to be sold).

        Disabled checks allow the trade; enabled checks fail closed when their
        data cannot be verified.
        """
        s = get_settings()
        if not s.onchain_enabled:
            return True, "onchain_disabled"
        try:
            from app.data.onchain import inflow_spike

            spiked, detail = await inflow_spike(symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("[ONCHAIN] %s check failed (%s) — rejecting", symbol, exc)
            return False, f"onchain_unavailable:{exc}"
        if spiked:
            return False, f"exchange inflow spike ({detail})"
        return True, detail

    async def _place_buy(self, symbol: str, sig, per_trade_usdt: Decimal) -> bool:
        entry_status = getattr(sig, "entry_status", EntryStatus.NOT_VALIDATED)
        if entry_status != EntryStatus.BUY_CONFIRMED:
            log.warning(
                "BUY blocked before sizing for %s: entry_status=%s",
                symbol, getattr(entry_status, "value", str(entry_status)),
            )
            return False
        plan = await self._buy_order_plan(symbol, per_trade_usdt)
        price = plan["price"]
        qty = plan["rounded_qty"]
        if qty <= 0 or not plan["meets_min"]:
            log.info("skip %s BUY: filters reject qty=%s price=%s", symbol, qty, price)
            return False
        agents = list(getattr(sig, "contributing_agents", []) or [])
        order = await self._submit(
            symbol, OrderSide.BUY, qty, agents,
            entry_confidence=float(getattr(sig, "confidence", 0.0) or 0.0),
            entry_strategy=(str(getattr(sig, "entry_strategy", "") or "") or None),
            entry_btc_regime=getattr(sig, "entry_btc_regime", None),
            entry_status=entry_status,
        )
        filled = self._order_filled(order)
        if getattr(sig, "decision_id", None) is not None:
            _reached, _status, outcome = self._order_outcome_labels(order)
            storage.update_tick_execution(
                sig.decision_id,
                outcome=outcome,
                submitted=order is not None,
                filled=filled,
                client_order_id=getattr(order, "client_order_id", None) if order else None,
                risk_passed=True,
            )
        return filled

    async def _buy_order_plan(self, symbol: str, per_trade_usdt: Decimal) -> dict[str, Decimal | bool | None]:
        price = await self._price(symbol)
        if self.state.mode == "live":
            price = financial_decimal(price, f"{symbol} price", positive=True)
            per_trade_usdt = financial_decimal(per_trade_usdt, "BUY notional", positive=True)
        raw_qty = (per_trade_usdt / price) if price > 0 else Decimal("0")
        if self.state.mode == "live":
            financial_decimal(raw_qty, "BUY quantity", positive=True)
        rounded_qty = filters.round_qty(symbol, raw_qty)
        min_check = filters.diagnostics(symbol, rounded_qty, price)
        return {
            "price": price,
            "per_trade_usdt": per_trade_usdt,
            "raw_qty": raw_qty,
            "rounded_qty": rounded_qty,
            "notional": rounded_qty * price,
            "min_qty": min_check.get("min_qty"),
            "min_notional": min_check.get("min_notional"),
            "meets_min": bool(min_check.get("meets_min")),
            "qty_ok": bool(min_check.get("qty_ok")),
            "notional_ok": bool(min_check.get("notional_ok")),
        }

    async def _place_sell(self, symbol: str, sig, free: Decimal) -> bool:
        price = await self._price(symbol)
        qty = filters.round_qty(symbol, free)
        if qty <= 0 or not filters.meets_min(symbol, qty, price):
            log.info("skip %s SELL: filters reject qty=%s", symbol, qty)
            return False
        agents = list(getattr(sig, "contributing_agents", []) or [])
        # Carry the strategy's own declared exit reason (e.g.
        # "mean_reversion_rsi_price") through to closed_trades instead of
        # letting it collapse into the generic "signal" bucket — required so
        # forensic queries can tell exactly which exit path produced a trade.
        sig_exit_reason = str(getattr(sig, "exit_reason", "") or "")
        if sig_exit_reason:
            agents = [*agents, f"exit:{sig_exit_reason}"]
        order = await self._submit(symbol, OrderSide.SELL, qty, agents)
        filled = self._order_filled(order)
        if getattr(sig, "decision_id", None) is not None:
            _reached, _status, outcome = self._order_outcome_labels(order)
            storage.update_tick_execution(
                sig.decision_id,
                outcome=outcome,
                submitted=order is not None,
                filled=filled,
                client_order_id=getattr(order, "client_order_id", None) if order else None,
                risk_passed=True,
            )
        return filled

    def _order_outcome_labels(self, order: Optional[Order]) -> tuple[bool, str, str]:
        """(reached_exchange, binance_response, final_outcome) for an order result.

        `_submit` returns None when it refused internally (locks, unresolved
        intents, final safety check) or the exchange confirmed the order absent;
        none of those is a Binance rejection.
        """
        if order is None:
            return False, "NOT_SUBMITTED", "rejected: not submitted (internal)"
        status = order.status.value
        if order.status is OrderStatus.DRY_RUN:
            return False, status, "simulated: dry-run order, nothing sent"
        if self._order_filled(order):
            return True, status, "executed"
        if self.state.mode == "paper":
            return False, status, f"simulated: paper order status {status}"
        if order.status is OrderStatus.REJECTED and not order.exchange_order_id:
            # The client's own kill-switch boundary returns REJECTED without
            # contacting Binance.US; only an exchange order id proves it was sent.
            return False, "NOT_SUBMITTED", "rejected: not submitted (client kill switch)"
        return True, status, f"rejected: exchange status {status}"

    @staticmethod
    def _order_filled(order: Optional[Order]) -> bool:
        """True only if the exchange actually filled the order (partial counts).

        `_submit` can return a non-None Order that never filled — a live order
        rejected/expired by Binance, or a config-drift DRY_RUN status — without
        raising. Callers MUST check this before treating a BUY/SELL as executed;
        otherwise cooldowns, position slots, and risk high-water-marks get
        updated for a trade that never actually happened on the exchange.
        """
        if order is None:
            return False
        filled = order.filled_quantity or Decimal("0")
        return order.status in _EXECUTED_STATUSES and filled > 0

    # ── Exchange-native protective stops (OFF by default; flag + canary gated) ──
    def _stop_allowed(self, symbol: str) -> bool:
        """Stops are placed/managed only when the flag is on, we're live, AND
        the symbol is on the canary allowlist — so enabling never touches
        positions outside the allowlist."""
        s = get_settings()
        if not (bool(getattr(s, "exchange_native_stops_enabled", False)) and self.state.mode == "live"):
            return False
        raw = (getattr(s, "exchange_native_stops_canary_symbols", "") or "").strip()
        if not raw:
            return False
        if raw.lower() == "all":
            return True
        return symbol.upper() in {x.strip().upper() for x in raw.split(",") if x.strip()}

    def _protective_stop_manager(self):
        from app.trading.protective_stops import ProtectiveStopManager
        return ProtectiveStopManager(BinanceUSClient())

    async def _software_stop_price(self, symbol: str, entry_price: Decimal) -> Decimal:
        """Entry-based ATR-scaled hard stop (the fixed floor)."""
        atr_pct = await self._atr_pct(symbol)
        stop_frac = risk.dynamic_stop_pct(atr_pct)
        return entry_price * (Decimal("1") - Decimal(str(stop_frac)))

    async def _effective_software_stop_price(self, symbol: str, entry_price: Decimal) -> Decimal:
        """The level the software loop would stop at RIGHT NOW: the higher of the
        ATR floor and the trailing floor (once armed) — drives the ratchet."""
        base_stop = await self._software_stop_price(symbol, entry_price)
        s = get_settings()
        hwm = risk.get_hwm(symbol)
        if hwm is not None:
            hwm = Decimal(str(hwm))
            trail_act = Decimal(str(getattr(s, "trailing_activation_pct", 0.05)))
            trail_dist = Decimal(str(getattr(s, "trailing_stop_pct", 0.03)))
            if hwm > entry_price * (Decimal("1") + trail_act):
                return max(base_stop, hwm * (Decimal("1") - trail_dist))
        return base_stop

    def _protective_stop_feasible(self, symbol: str, qty: Decimal, entry_price: Decimal, entry_ts: str,
                                  software_stop: Decimal, min_notional: Decimal) -> tuple[bool, str]:
        """Pre-BUY check: can we place a protective stop? Used to BLOCK an entry
        we couldn't protect. Always feasible when the feature is off for this
        symbol (returns True)."""
        if not self._stop_allowed(symbol):
            return True, "stops_disabled"
        from app.trading.protective_stops import ProtectiveStopManager
        mgr = ProtectiveStopManager(BinanceUSClient())
        plan = mgr.plan(symbol, qty, software_stop, entry_ts)
        return ProtectiveStopManager.feasible(plan, min_notional=min_notional)

    async def _place_protective_stop(
        self, symbol: str, qty: Decimal, entry_price: Decimal, entry_ts: str
    ) -> bool:
        """Place the exchange-native backstop after a BUY fill. On failure the
        position is UNPROTECTED -> loud alert + halt new entries (per spec).
        No-op (returns True) when disabled/not-allowlisted."""
        if not self._stop_allowed(symbol):
            return True
        try:
            held = (position_guards.get() or {}).get(symbol.upper())
            acquired = False
            lock_name = lock_owner = ""
            if held is None:
                acquired, lock_name, lock_owner = self._acquire_managed_position_guard(
                    symbol, "protective-stop-place"
                )
                if not acquired:
                    raise RuntimeError("managed position is busy with another risk operation")
            elif held.quarantined:
                raise RuntimeError("managed position is quarantined")
            try:
                mgr = self._protective_stop_manager()
                software_stop = await self._software_stop_price(symbol, entry_price)
                order = await mgr.place(mgr.plan(symbol, qty, software_stop, entry_ts))
                if order is None:
                    quarantine_position(symbol, "protective stop placement outcome unresolved")
                    raise RuntimeError("place_stop_loss returned None")
            finally:
                if acquired:
                    self._release_managed_position_guard(lock_name, owner=lock_owner)
            return True
        except Exception as exc:  # noqa: BLE001
            log.critical(
                "PROTECTIVE STOP MISSING for %s (%s) — halting new entries", symbol, exc
            )
            try:
                from app.trading import watchdog
                watchdog.trigger_emergency_halt(
                    f"protective stop not placed for {symbol}",
                    level="new_entries_blocked",
                )
            except Exception:  # noqa: BLE001
                pass
            return False

    async def _cancel_stop_before_exit(self, symbol: str, entry_ts: str) -> str:
        """Cancel the resting stop so its locked balance frees up for the SELL.
        'canceled' | 'absent' (may have fired) | 'disabled'."""
        if not self._stop_allowed(symbol):
            return "disabled"
        return await self._protective_stop_manager().cancel(symbol, entry_ts)

    async def _detect_stop_fill(self, symbol: str, entry_ts: str):
        if not self._stop_allowed(symbol):
            return None
        return await self._protective_stop_manager().detect_fill(symbol, entry_ts)

    async def _record_exchange_stop_exit(self, symbol: str, fill: dict) -> None:
        """The exchange stop already sold the position — record the exit at its
        ACTUAL fill price/fee and close the book row (never a second SELL)."""
        try:
            priced = financial_decimal(fill.get("fill_price"), "stop fill price", positive=True)
            pos = storage.get_position(symbol, mode=self.state.mode)
            _qty, entry_price = live_position_values(pos)
            mfe_pct, mae_pct = risk.mfe_mae_pct(symbol, entry_price)
            fee = fill.get("fee")
            if fee is not None:
                fee = financial_decimal(fee, "stop fill fee")
            actual_fee = float(fee) if fee is not None and fill.get("fee_asset") == "USDT" else None
            storage.close_position(
                symbol=symbol, mode=self.state.mode, exit_price=priced,
                exit_reason="exchange_stop", mfe_pct=mfe_pct, mae_pct=mae_pct,
                actual_fee_usdt=actual_fee,
            )
            risk.clear_hwm(symbol); risk.clear_tp1(symbol); risk.clear_tp2(symbol)
            log.warning("EXCHANGE STOP filled %s at %s — recorded exit (no double-sell)",
                        symbol, priced)
        except Exception as exc:  # noqa: BLE001
            quarantine_position(symbol, f"protective stop fill accounting failed: {type(exc).__name__}")
            log.error("failed to record exchange_stop exit for %s: %s", symbol, exc)

    async def _replace_stop_remaining(self, symbol: str, entry_ts: str) -> None:
        """After a TP1/TP2 partial, re-place the stop for the REMAINING qty."""
        if not self._stop_allowed(symbol):
            return
        pos = storage.get_position(symbol, mode=self.state.mode)
        if not pos:
            return
        qty, entry_price = live_position_values(pos)
        software_stop = await self._effective_software_stop_price(
            symbol, entry_price
        )
        await self._protective_stop_manager().replace(
            symbol, qty, software_stop, entry_ts
        )

    async def reconcile_protective_stops(self) -> dict:
        """Startup/periodic: ensure every ALLOWLISTED live position has its
        backstop, ratchet it up with the trailing floor, and flag unmatched
        stops for review. No-op when disabled."""
        s = get_settings()
        if not (bool(getattr(s, "exchange_native_stops_enabled", False)) and self.state.mode == "live"):
            return {"skipped": "disabled"}
        positions = {
            position["symbol"]: position for position in storage.all_positions()
            if position.get("mode") == "live" and self._stop_allowed(position["symbol"])
        }
        existing = await self._protective_stop_manager().list_bot_stops()
        symbols = set(positions)
        for order in existing:
            symbol = order.get("symbol")
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("protective stop has no valid symbol")
            symbols.add(symbol)
        summary = {"placed": [], "failed": [], "kept": [], "canceled_orphans": []}
        for symbol in sorted(symbols):
            try:
                acquired, lock_name, lock_owner = self._acquire_managed_position_guard(
                    symbol, "protective-stop-reconcile"
                )
            except Exception as exc:  # noqa: BLE001
                log.error("protective-stop lock failed for %s: %s", symbol, exc)
                summary["failed"].append(symbol)
                continue
            if not acquired:
                summary["failed"].append(symbol)
                continue
            try:
                current = [
                    position for position in storage.all_positions()
                    if position.get("mode") == "live"
                    and position.get("symbol") == symbol
                    and self._stop_allowed(symbol)
                ]
                if len(current) > 1:
                    raise RuntimeError("multiple live positions for one symbol")
                result = await self._reconcile_protective_stops_locked(
                    current, symbol=symbol
                )
                for key in summary:
                    summary[key].extend(result[key])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                quarantine_position(symbol, f"protective-stop reconciliation failed: {type(exc).__name__}")
                log.exception("protective-stop reconciliation failed for %s", symbol)
                summary["failed"].append(symbol)
            finally:
                self._release_managed_position_guard(lock_name, owner=lock_owner)
        return summary

    async def _reconcile_protective_stops_locked(self, positions: list[dict], *, symbol: str) -> dict:
        from app.trading.protective_stops import ProtectiveStopManager

        client = BinanceUSClient()
        mgr = ProtectiveStopManager(client)
        existing = {o.get("clientOrderId"): o for o in await mgr.list_bot_stops(symbol)}
        account = await client.account()
        _totals, free_balances = exchange_balance_maps(account)
        desired = {}
        plans = []  # (symbol, qty, effective_software_stop, entry_ts)
        for p in positions:
            sym = p["symbol"]
            entry_ts = str(p.get("entry_ts"))
            position_qty, entry_price = live_position_values(p)
            eff = await self._effective_software_stop_price(sym, entry_price)
            candidate = mgr.plan(sym, position_qty, eff, entry_ts)
            existing_stop = existing.get(candidate.coid)
            base_asset = sym.upper().removesuffix("USDT")
            if base_asset not in _totals:
                raise ValueError(f"missing total balance for {sym}")
            qty = filters.round_qty(sym, min(position_qty, _totals[base_asset]))
            if qty <= 0:
                raise ValueError(f"protective stop cannot cover any balance for {sym}")
            if existing_stop is None:
                free_qty = free_balances.get(base_asset)
                if free_qty is None or free_qty < qty:
                    raise ValueError(f"free balance cannot cover a complete protective stop for {sym}")
            desired[sym] = mgr.plan(sym, qty, eff, entry_ts)
            plans.append((sym, qty, eff, entry_ts))
        summary = await mgr.reconcile(desired, symbol=symbol)
        if summary.get("failed"):
            try:
                from app.trading import watchdog

                watchdog.trigger_emergency_halt(
                    "protective stops failed for " + ",".join(summary["failed"]),
                    level="new_entries_blocked",
                )
            except Exception:  # noqa: BLE001
                log.exception("failed to engage halt after protective-stop reconciliation failure")
        if not summary.get("failed"):
            for sym, qty, eff, entry_ts in plans:
                await mgr.ratchet(sym, qty, eff, entry_ts)
        return summary

    async def _submit(
        self,
        symbol: str,
        side: OrderSide,
        qty: Decimal,
        agents: list[str],
        *,
        entry_confidence: Optional[float] = None,
        entry_strategy: Optional[str] = None,
        entry_btc_regime: Optional[int] = None,
        entry_status: EntryStatus = EntryStatus.NOT_VALIDATED,
        _managed_position_lock_held: bool = False,
    ) -> Optional[Order]:
        settings = get_settings()
        if self.state.mode == "live":
            try:
                qty = financial_decimal(qty, "order quantity", positive=True)
            except ValueError as exc:
                self.state.last_error = f"{side.value} blocked: invalid order quantity"
                log.error("live %s rejected for %s: %s", side.value, symbol, exc)
                return None
        if side is OrderSide.BUY and entry_status != EntryStatus.BUY_CONFIRMED:
            reason = "BUY entry confirmation missing"
            log.error("BUY rejected for %s: entry_status=%s", symbol, entry_status)
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal="BUY",
                risk_passed=False,
                execution_attempted=False,
                final_outcome=f"rejected: {reason}",
                detail={"entry_status": getattr(entry_status, "value", str(entry_status))},
            )
            return None
        if hasattr(settings, "ledger_mode") and settings.ledger_mode != self.state.mode:
            self.state.last_error = "mode mismatch; order submission rejected"
            return None
        position_lock_name = None
        position_lock_owner = None
        acquired_position_lock = False
        if (
            self.state.mode == "live"
            and (
                side is OrderSide.BUY
                or (side is OrderSide.SELL and not _managed_position_lock_held)
            )
        ):
            try:
                (
                    acquired_position_lock,
                    position_lock_name,
                    position_lock_owner,
                ) = self._acquire_managed_position_guard(symbol, f"market-{side.value.lower()}")
            except Exception as exc:  # noqa: BLE001
                self.state.last_error = f"{side.value} blocked: managed-position lock unavailable"
                log.exception("live %s lock unavailable for %s", side.value, symbol)
                return None
            if not acquired_position_lock:
                self.state.last_error = f"{side.value} blocked: managed position is being managed"
                log.warning("live %s skipped for %s: managed-position lock is busy", side.value, symbol)
                return None

        order_lock = f"order:{self.state.mode}:{symbol}:{side.value}"
        owner = f"{self._owner}-{uuid.uuid4().hex[:8]}"
        acquired_order_lock = False
        try:
            if not storage.try_acquire_lock(order_lock, ttl_seconds=300.0, owner=owner):
                log.warning("order skipped: another submission is active for %s %s", symbol, side.value)
                return None
            acquired_order_lock = True
            unresolved = [intent for intent in storage.pending_order_intents(self.state.mode)
                          if intent["symbol"] == symbol and intent["side"] == side.value]
            if unresolved:
                self.state.last_error = "unresolved order intent; verify exchange before retrying"
                return None
            if side is OrderSide.SELL:
                position = storage.get_position(symbol, mode=self.state.mode)
                if position is None:
                    log.warning("SELL skipped: tracked position no longer exists for %s", symbol)
                    return None
                if self.state.mode == "live":
                    try:
                        live_position_values(position)
                    except ValueError as exc:
                        self.state.last_error = "SELL blocked: invalid live position"
                        log.error("live SELL rejected for %s: %s", symbol, exc)
                        return None
                if self.state.mode == "live" and self._stop_allowed(symbol):
                    stop_state, _stop = await self._protective_stop_manager().inspect(
                        symbol, str(position.get("entry_ts") or "")
                    )
                    if stop_state not in {"absent", "canceled"}:
                        self.state.last_error = (
                            f"SELL blocked: protective-stop state is {stop_state}"
                        )
                        log.warning(
                            "live SELL skipped for %s: protective-stop state is %s",
                            symbol, stop_state,
                        )
                        return None
                if not any(agent.startswith("risk:") for agent in agents):
                    qty = min(qty, Decimal(str(position["qty"])))
                if qty <= 0:
                    return None
            order = await self._submit_locked(
                symbol, side, qty, agents,
                entry_confidence=entry_confidence,
                entry_strategy=entry_strategy,
                entry_btc_regime=entry_btc_regime,
                entry_status=entry_status,
            )
            if self.state.mode == "live" and side is OrderSide.SELL and (
                order is None or order.status is not OrderStatus.FILLED
                or order.filled_quantity != qty
            ):
                quarantine_position(
                    symbol, "market SELL outcome unresolved or partial",
                    order.client_order_id if order else None,
                )
            return order
        finally:
            if acquired_order_lock:
                storage.release_lock(order_lock, owner=owner)
            if acquired_position_lock and position_lock_name and position_lock_owner:
                self._release_managed_position_guard(position_lock_name, owner=position_lock_owner)

    async def _submit_locked(
        self,
        symbol: str,
        side: OrderSide,
        qty: Decimal,
        agents: list[str],
        *,
        entry_confidence: Optional[float] = None,
        entry_strategy: Optional[str] = None,
        entry_btc_regime: Optional[int] = None,
        entry_status: EntryStatus = EntryStatus.NOT_VALIDATED,
    ) -> Optional[Order]:
        if self.state.mode == "live":
            try:
                qty = financial_decimal(qty, "order quantity", positive=True)
            except ValueError as exc:
                self.state.last_error = f"{side.value} blocked: invalid order quantity"
                log.error("live %s rejected for %s: %s", side.value, symbol, exc)
                return None
        if self.state.mode == "live" and symbol.upper() not in (position_guards.get() or {}):
            try:
                acquired_position, name, position_owner = self._acquire_managed_position_guard(
                    symbol, f"{side.value.lower()}-authorization"
                )
            except Exception:
                log.exception("live %s position lock unavailable for %s", side.value, symbol)
                return None
            if not acquired_position:
                log.warning(
                    "live %s blocked for %s: position lock is busy or quarantined",
                    side.value, symbol,
                )
                return None
            try:
                order = await self._submit_locked(
                    symbol, side, qty, agents,
                    entry_confidence=entry_confidence,
                    entry_strategy=entry_strategy,
                    entry_btc_regime=entry_btc_regime,
                    entry_status=entry_status,
                )
                if side is OrderSide.SELL and (
                    order is None or order.status is not OrderStatus.FILLED
                    or order.filled_quantity != qty
                ):
                    quarantine_position(
                        symbol, "market SELL outcome unresolved or partial",
                        order.client_order_id if order else None,
                    )
                return order
            finally:
                self._release_managed_position_guard(name, owner=position_owner)

        if self.state.mode != "live" or side is not OrderSide.BUY:
            return await self._submit_locked_impl(
                symbol, side, qty, agents,
                entry_confidence=entry_confidence,
                entry_strategy=entry_strategy,
                entry_btc_regime=entry_btc_regime,
                entry_status=entry_status,
            )

        owner = f"{os.getpid()}-live-buy-{uuid.uuid4().hex}"
        try:
            acquired = storage.try_acquire_lock(
                LIVE_BUY_RECONCILIATION_LOCK,
                ttl_seconds=max(
                    300,
                    int(getattr(get_settings(), "autopilot_tick_timeout_seconds", 50)) + 30,
                ),
                owner=owner,
            )
        except Exception as exc:  # noqa: BLE001
            self.state.last_error = "live BUY blocked: reconciliation authorization lock unavailable"
            log.exception("live BUY authorization lock unavailable for %s", symbol)
            trade_audit_logger.log_event(
                mode="live", symbol=symbol, signal="BUY", risk_passed=False,
                execution_attempted=False,
                final_outcome="reconciliation_authorization_lock_unavailable",
                detail={"exception": type(exc).__name__},
            )
            return None
        if not acquired:
            self.state.last_error = "live BUY blocked: reconciliation is active"
            trade_audit_logger.log_event(
                mode="live", symbol=symbol, signal="BUY", risk_passed=False,
                execution_attempted=False,
                final_outcome="reconciliation_authorization_busy",
                detail={"lock": LIVE_BUY_RECONCILIATION_LOCK},
            )
            return None
        try:
            return await self._submit_locked_impl(
                symbol, side, qty, agents,
                entry_confidence=entry_confidence,
                entry_strategy=entry_strategy,
                entry_btc_regime=entry_btc_regime,
                entry_status=entry_status,
            )
        finally:
            guard = (position_guards.get() or {}).get(symbol.upper())
            retain_lock = False
            if (
                guard is not None and not guard.quarantined
                and isinstance(sys.exception(), asyncio.CancelledError)
            ):
                guard.quarantine("live BUY authorization cancelled")
            if guard is not None and guard.quarantined:
                try:
                    retain_lock = any(
                        intent.get("symbol") == symbol and intent.get("side") == "BUY"
                        for intent in storage.pending_order_intents("live")
                    )
                except Exception:
                    retain_lock = True
                    log.exception("cannot verify unresolved BUY intent for %s", symbol)
            if retain_lock:
                log.critical(
                    "retaining live BUY/reconciliation lock: %s has a quarantined unresolved BUY",
                    symbol,
                )
            else:
                storage.release_lock(LIVE_BUY_RECONCILIATION_LOCK, owner=owner)

    async def _submit_locked_impl(
        self,
        symbol: str,
        side: OrderSide,
        qty: Decimal,
        agents: list[str],
        *,
        entry_confidence: Optional[float] = None,
        entry_strategy: Optional[str] = None,
        entry_btc_regime: Optional[int] = None,
        entry_status: EntryStatus = EntryStatus.NOT_VALIDATED,
    ) -> Optional[Order]:
        from app.trading.execution_context import current_execution, record_error

        if side is OrderSide.BUY and entry_status != EntryStatus.BUY_CONFIRMED:
            reason = "BUY entry confirmation missing"
            log.critical(
                "BUY blocked at submission boundary for %s: entry_status=%s",
                symbol, getattr(entry_status, "value", str(entry_status)),
            )
            trade_audit_logger.log_event(
                mode=self.state.mode,
                symbol=symbol,
                signal="BUY",
                risk_passed=False,
                execution_attempted=False,
                final_outcome=f"rejected: {reason}",
                detail={"entry_status": getattr(entry_status, "value", str(entry_status))},
            )
            return None

        execution = current_execution.get()
        if self.state.mode == "paper":
            order = await paper_exchange.place_order(
                symbol=symbol, side=side, quantity=qty, agents=agents,
                entry_confidence=entry_confidence, entry_strategy=entry_strategy,
                entry_btc_regime=entry_btc_regime,
            )
            if execution is not None:
                execution["orders"].append({
                    "symbol": symbol, "side": side.value,
                    "client_order_id": order.client_order_id,
                    "status": order.status.value, "submitted": True,
                    "filled": self._order_filled(order),
                    "filled_quantity": str(order.filled_quantity),
                    "average_price": str(order.avg_fill_price),
                })
        else:
            if side is OrderSide.BUY:
                allowed, reason, detail = await self._final_live_buy_safety_check(
                    symbol=symbol, qty=qty
                )
                if not allowed:
                    self.state.last_error = f"live BUY blocked: {reason}"
                    log.critical("LIVE BUY BLOCKED %s: %s", symbol, reason)
                    trade_audit_logger.log_event(
                        mode="live",
                        symbol=symbol,
                        signal="BUY",
                        execution_attempted=False,
                        final_outcome=reason,
                        detail=detail,
                    )
                    return None
            client = BinanceUSClient()
            coid = client.generate_client_order_id()
            intent = {"client_order_id": coid, "tick_id": (execution or {}).get("tick_id"),
                      "mode": self.state.mode, "symbol": symbol, "side": side.value, "qty": str(qty)}
            storage.record_order_intent(intent)
            response = {**intent, "status": "SUBMITTING", "submitted": True, "filled": False}
            if execution is not None:
                execution["orders"].append(response)
            try:
                order = await client.place_order(
                    symbol=symbol,
                    side=side,
                    type=OrderType.MARKET,
                    quantity=qty,
                    client_order_id=coid,
                )
            except asyncio.CancelledError:
                response["status"] = "UNKNOWN"
                storage.update_order_intent(coid, "UNKNOWN", response)
                storage.kv_set("order_outcome_unknown", intent)
                from app.trading import watchdog
                watchdog.trigger_emergency_halt("order submission cancelled; verify client order ID", level="order_outcome_unknown")
                raise
            except InvalidOrderResponse as exc:
                response["status"] = "UNKNOWN"
                storage.update_order_intent(coid, "UNKNOWN", response)
                storage.kv_set("order_outcome_unknown", intent)
                self.state.last_error = f"ORDER OUTCOME UNKNOWN for {symbol} {side.value} coid={coid}"
                from app.trading import watchdog
                watchdog.trigger_emergency_halt(
                    "invalid order response; verify client order ID",
                    level="order_outcome_unknown",
                )
                record_error("exchange_submission", exc)
                return None
            except Exception as exc:  # noqa: BLE001
                order = await self._resolve_order_after_exception(
                    symbol=symbol,
                    side=side,
                    qty=qty,
                    coid=coid,
                    exc=exc,
                )
                if order is None:
                    response["status"] = "UNKNOWN" if "UNKNOWN" in self.state.last_error else "REJECTED"
                    storage.update_order_intent(coid, response["status"], response)
                    record_error("exchange_submission", exc)
                    return None
            response.update(status=order.status.value, filled=self._order_filled(order),
                            filled_quantity=str(order.filled_quantity), average_price=str(order.avg_fill_price),
                            exchange_order_id=order.exchange_order_id)
            if order.status in (OrderStatus.DRY_RUN, OrderStatus.REJECTED):
                response["submitted"] = False
            # Only mirror a live order into our book if the exchange actually
            # filled it. Recording the *requested* qty on a partial fill (or a
            # config-drift DRY_RUN) would leave a phantom/oversized position the
            # next SELL could try to over-dump. Use the executed quantity and
            # the real average fill price so our book matches Binance exactly.
            filled = order.filled_quantity or Decimal("0")
            if not self._order_filled(order):
                log.error(
                    "LIVE order NOT filled — not recording: %s %s qty=%s status=%s "
                    "filled=%s coid=%s",
                    symbol, side.value, qty, order.status, filled,
                    order.client_order_id,
                )
                self.state.last_error = (
                    f"{symbol} {side.value} not filled (status={order.status})"
                )
                storage.update_order_intent(coid, order.status.value, response)
                return order
            if filled < qty:
                log.warning(
                    "LIVE partial fill %s %s: requested=%s filled=%s coid=%s",
                    symbol, side.value, qty, filled, order.client_order_id,
                )
            try:
                position_qty = filled
                if side is OrderSide.BUY:
                    position_qty = filters.round_qty(
                        symbol,
                        _net_buy_position_qty(
                            symbol, filled, order.commission, order.commission_asset,
                            (order.raw or {}).get("fills") if isinstance(order.raw, dict) else None,
                        ),
                    )
                    if position_qty <= 0:
                        raise ValueError("net buy position quantity rounds to zero")
                price = financial_decimal(order.avg_fill_price, "actual fill price", positive=True)
                order_fee_usdt = (
                    float(order.commission)
                    if order.commission is not None and order.commission_asset == "USDT"
                    else 0
                )
                pos = next((position for position in storage.all_positions()
                            if position["symbol"] == symbol and position["mode"] == "live"), None)
                mfe_pct, mae_pct = risk.mfe_mae_pct(symbol, Decimal(str((pos or {}).get("entry_price") or 0)))
                commission = float(order.commission) if order.commission is not None and order.commission_asset == "USDT" else None
                storage.record_live_fill(
                    symbol=symbol, side=side.value, qty=filled, position_qty=position_qty,
                    price=price, fee=order_fee_usdt, client_order_id=order.client_order_id,
                    agents=agents, entry_confidence=entry_confidence, entry_strategy=entry_strategy,
                    entry_btc_regime=entry_btc_regime, entry_fee_usdt=commission,
                    exit_fee_usdt=commission, mfe_pct=mfe_pct, mae_pct=mae_pct,
                    status=order.status.value, response=response,
                )
                if side is OrderSide.BUY:
                    pos_row = storage.get_position(symbol, mode=self.state.mode)
                    await self._place_protective_stop(
                        symbol, position_qty, Decimal(str(price)),
                        str((pos_row or {}).get("entry_ts") or ""),
                    )
            except Exception as exc:  # noqa: BLE001
                if side is OrderSide.SELL:
                    quarantine_position(
                        symbol, f"SELL fill accounting failed: {type(exc).__name__}", coid
                    )
                record_error("fill_accounting", exc)
                log.critical(
                    "LIVE order filled but local persistence failed for %s %s coid=%s: %s; "
                    "blocking new entries until reconciliation",
                    symbol, side.value, order.client_order_id, exc,
                )
                try:
                    from app.trading import watchdog

                    watchdog.trigger_emergency_halt(
                        f"filled {side.value} {symbol} could not be persisted",
                        level="new_entries_blocked",
                    )
                except Exception as halt_exc:  # noqa: BLE001
                    log.error("failed to engage halt after persistence failure: %s", halt_exc)
        self.state.trades_executed += 1
        return order

    async def _final_live_buy_safety_check(
        self, *, symbol: str, qty: Decimal
    ) -> tuple[bool, str, dict]:
        """Last mutable-state check before a Binance.US BUY submission.

        Earlier strategy gates decide whether a setup is desirable. This guard
        decides whether it is still safe to submit right now. Any unreadable or
        inconsistent state rejects the entry; protective SELLs never use it.
        """
        detail = {
            "pid": os.getpid(),
            "revision": _active_revision(),
            "symbol": symbol,
            "qty": str(qty),
        }
        try:
            settings = get_settings()
            detail["live_buys_enabled"] = settings.live_buys_enabled
            if not settings.live_buys_enabled:
                return False, "live_buy_kill_switch", detail
            if not self.state.running or self.state.mode != "live":
                return False, "autopilot_not_running_live", detail
            try:
                reconciliation_states = storage.reconciliation_states()
            except Exception as exc:  # noqa: BLE001
                detail["reconciliation_state_error"] = type(exc).__name__
                return False, "reconciliation_state_unavailable", detail
            if not isinstance(reconciliation_states, list):
                detail["reconciliation_state_error"] = "invalid_state_collection"
                return False, "reconciliation_state_unavailable", detail
            if reconciliation_states:
                detail["reconciliation_states"] = [
                    {
                        "mode": state.get("mode") if isinstance(state, dict) else None,
                        "symbol": state.get("symbol") if isinstance(state, dict) else None,
                        "status": state.get("status") if isinstance(state, dict) else None,
                        "reason": state.get("reason") if isinstance(state, dict) else None,
                    }
                    for state in reconciliation_states
                ]
                return False, "reconciliation_unresolved", detail
            try:
                unresolved_intents = storage.unresolved_order_intents("live")
            except Exception as exc:  # noqa: BLE001
                detail["order_intent_state_error"] = type(exc).__name__
                return False, "order_intent_state_unavailable", detail
            if not isinstance(unresolved_intents, list):
                detail["order_intent_state_error"] = "invalid_state_collection"
                return False, "order_intent_state_unavailable", detail
            if unresolved_intents:
                detail["unresolved_order_intents"] = [
                    {
                        "symbol": item.get("symbol"),
                        "side": item.get("side"),
                        "status": item.get("status"),
                    }
                    for item in unresolved_intents[:20]
                    if isinstance(item, dict)
                ]
                return False, "unresolved_order_intents", detail
            try:
                financial_decimal(self.state.starting_balance_usdt, "starting equity", positive=True)
            except ValueError:
                return False, "baseline_unavailable", detail
            if not filters.loaded:
                return False, "exchange_filters_unavailable", detail
            for key in ("drawdown_halt", "emergency_halt", "tick_protection"):
                value = storage.kv_get(key)
                detail[key] = value
                if not isinstance(value, dict):
                    return False, f"safety_state_unknown:{key}", detail
                if not isinstance(value.get("active"), bool):
                    return False, f"safety_state_corrupt:{key}", detail
                if value["active"]:
                    return False, key, detail
            entry_status = storage.kv_get("entry_status")
            detail["entry_status"] = entry_status
            if not isinstance(entry_status, dict):
                return False, "safety_state_unknown:entry_status", detail
            if not isinstance(entry_status.get("entry_halted"), bool):
                return False, "safety_state_corrupt:entry_status", detail
            if entry_status["entry_halted"]:
                return False, "entry_status_halted", detail
            risk_status = storage.kv_get("risk_loop_status")
            risk_heartbeat = storage.kv_get("risk_loop_last_run")
            detail["risk_loop_status"] = risk_status
            detail["risk_loop_last_run"] = risk_heartbeat
            if not isinstance(risk_status, dict) or risk_status.get("success") is not True:
                return False, "risk_loop_unhealthy", detail
            try:
                risk_heartbeat_at = float(risk_heartbeat)
            except (TypeError, ValueError):
                return False, "risk_loop_heartbeat_unavailable", detail
            now = time.time()
            max_risk_age = max(
                60,
                int(getattr(settings, "risk_manager_loop_seconds", 15)) * 6,
            )
            if (
                not math.isfinite(risk_heartbeat_at)
                or risk_heartbeat_at - now > 60
                or now - risk_heartbeat_at > max_risk_age
            ):
                return False, "risk_loop_heartbeat_stale", detail
            if bool(getattr(settings, "risk_loop_in_process_enabled", True)):
                from app.trading import risk_loop

                worker = risk_loop._task
                if worker is None or worker.done():
                    return False, "risk_loop_worker_unavailable", detail
            qty = financial_decimal(qty, "BUY quantity", positive=True)
            if not filters.is_listed(symbol):
                return False, "exchange_filter_reject", detail
            price = financial_decimal(await self._price(symbol), "BUY price", positive=True)
            detail["price"] = str(price)
            if not filters.meets_min(symbol, qty, price):
                return False, "exchange_filter_reject", detail
            snapshot = await portfolio_snapshot(mode="live")
            equity, usdt_free, _free_balances = validate_live_snapshot(snapshot)
            if not snapshot["can_trade"]:
                return False, "exchange_account_not_tradeable", detail
            order_notional = financial_decimal(qty * price, "BUY notional", positive=True)
            detail["usdt_free"] = str(usdt_free)
            detail["order_notional"] = str(order_notional)
            if usdt_free < order_notional:
                return False, "insufficient_usdt", detail
            open_positions = [position for position in storage.all_positions() if position["mode"] == "live"]
            for position in open_positions:
                live_position_values(position)
            balances = balance_map(snapshot["all_balances"], "total balances")
            open_count, held = await self._count_non_dust_positions(open_positions=open_positions, balances=balances)
            aggressive, _reason = self._aggressive_mode_active()
            current = next((position for position in open_positions if position["symbol"] == symbol), None)
            decision = RiskManager().evaluate_entry(
                mode="live", total_equity_usdt=equity, open_positions=open_count,
                long_exposure_pct=float((equity-usdt_free)/equity) if equity > 0 else 0,
                entry_price=price, aggressive_mode=aggressive,
                is_pyramid=symbol in held,
                current_position_notional=(
                    financial_decimal(live_position_values(current)[0] * price, "position notional", positive=True)
                    if current else Decimal("0")
                ),
            )
            if not decision.allow:
                return False, decision.reason, detail
            budget = financial_decimal(decision.notional_usdt, "risk budget", positive=True)
            if order_notional > budget:
                return False, "order_exceeds_risk_budget", detail
            return True, "ok", detail
        except Exception as exc:  # noqa: BLE001
            detail["exception"] = str(exc)
            return False, "final_safety_check_failed", detail

    async def _resolve_order_after_exception(
        self,
        *,
        symbol: str,
        side: OrderSide,
        qty: Decimal,
        coid: str,
        exc: Exception,
    ) -> Optional[Order]:
        """Resolve live order outcome after a placement exception.

        Never guesses. If outcome cannot be proven, block new entries via the
        watchdog emergency-halt path instead of risking duplicate fills.
        """
        client = BinanceUSClient()
        # A BUY's unresolved outcome is protected by the unknown-intent protocol
        # below (intent UNKNOWN + order_outcome_unknown halt), so a failed lookup
        # must not quarantine the symbol's guard and stop an existing position's
        # exits. The guard's lock row stays held (no concurrent operation); only
        # the in-context attribution is withheld for this read. SELL outcomes
        # keep guard-attributed, quarantining confirmation.
        guards = position_guards.get() or {}
        token = (
            position_guards.set({k: v for k, v in guards.items() if k != symbol.upper()})
            if side is OrderSide.BUY else None
        )
        try:
            outcome, raw = await client.get_order_by_client_id(symbol, coid)
        finally:
            if token is not None:
                position_guards.reset(token)
        if outcome == "found" and isinstance(raw, dict):
            recovered = client.order_from_raw(
                symbol=symbol,
                side=side,
                type=OrderType.MARKET,
                quantity=qty,
                client_order_id=coid,
                raw=raw,
            )
            log.warning(
                "order placement raised but outcome recovered from exchange: %s %s coid=%s status=%s filled=%s err=%s",
                symbol,
                side.value,
                coid,
                recovered.status,
                recovered.filled_quantity,
                exc,
            )
            return recovered

        if outcome == "confirmed_absent":
            self.state.last_error = (
                f"{symbol} {side.value} placement exception but order confirmed not placed "
                f"(coid={coid}): {exc}"
            )
            log.error(self.state.last_error)
            return None

        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "mode": self.state.mode,
            "symbol": symbol,
            "side": side.value,
            "qty": str(qty),
            "client_order_id": coid,
            "error": str(exc),
            "outcome": outcome,
        }
        storage.kv_set("order_outcome_unknown", payload)
        try:
            from app.trading import watchdog as watchdog_module

            watchdog_module.trigger_emergency_halt(
                (
                    f"order outcome unknown for {symbol} {side.value} coid={coid}; "
                    "new entries blocked until operator verifies exchange state"
                ),
                level="order_outcome_unknown",
            )
        except Exception as halt_exc:  # noqa: BLE001
            log.error("failed to trigger emergency halt for unknown order outcome: %s", halt_exc)
        self.state.last_error = (
            f"ORDER OUTCOME UNKNOWN for {symbol} {side.value} coid={coid}; "
            "new entries halted"
        )
        log.critical("%s; original error=%s", self.state.last_error, exc)
        return None


autopilot = Autopilot()
