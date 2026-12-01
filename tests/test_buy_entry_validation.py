from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

from app.config import Settings, Timeframe
from app.signals import EntryStatus, Signal, SignalAction
from app.trading import autopilot as autopilot_module
from app.trading.autopilot import Autopilot


async def test_high_confidence_unconfirmed_buy_is_audited_and_never_placed(monkeypatch):
    settings = Settings(
        _env_file=None,
        paper_trading=True,
        dynamic_threshold_enabled=False,
        ml_gate_enabled=False,
        aggressive_mode_enabled=False,
    )
    audits = []
    tick_debug = {}
    place_buy = AsyncMock(return_value=True)

    async def snapshot(*, mode):
        assert mode == "paper"
        return {
            "usdt_cash": Decimal("100"),
            "total_usdt": Decimal("100"),
            "all_balances": {"USDT": Decimal("100")},
            "free_balances": {"USDT": Decimal("100")},
        }

    monkeypatch.setattr(autopilot_module, "get_settings", lambda: settings)
    monkeypatch.setattr(autopilot_module, "portfolio_snapshot", snapshot)
    monkeypatch.setattr(autopilot_module.storage, "all_positions", lambda: [])
    monkeypatch.setattr(autopilot_module.trade_audit_logger, "log_event", lambda **row: audits.append(row))
    monkeypatch.setattr(Autopilot, "_entry_block_reason", lambda _self: None)
    monkeypatch.setattr(Autopilot, "_count_non_dust_positions", AsyncMock(return_value=(0, set())))
    monkeypatch.setattr(Autopilot, "_aggressive_mode_active", lambda _self: (False, "disabled"))
    monkeypatch.setattr(
        Autopilot,
        "_persist_skip_stats",
        lambda _self, _counter, debug, *, total: tick_debug.update(debug),
    )
    monkeypatch.setattr(Autopilot, "_place_buy", place_buy)

    signal = Signal(
        agent="test",
        symbol="BTCUSDT",
        timeframe=Timeframe.D1,
        action=SignalAction.BUY,
        confidence=0.99,
        entry_status=EntryStatus.BUY_SETUP,
    )
    autopilot = Autopilot()
    autopilot.state.mode = "paper"

    await autopilot._execute({"BTCUSDT": signal})

    place_buy.assert_not_awaited()
    assert tick_debug["BTCUSDT"]["final_reason"] == "entry_confirmation"
    assert tick_debug["BTCUSDT"]["filters"]["entry_confirmation"]["ok"] is False
    assert audits[-1]["risk_passed"] is False
    assert audits[-1]["execution_attempted"] is False
