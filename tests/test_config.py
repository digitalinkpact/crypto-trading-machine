"""Sanity tests — never hit Binance.US from unit tests."""
from app.config import SYMBOLS, TIMEFRAMES, Settings, Timeframe, get_settings


def test_universe_size():
    assert len(SYMBOLS) == 25
    assert len(set(SYMBOLS)) == 25  # unique


def test_timeframes():
    assert TIMEFRAMES == (Timeframe.H1, Timeframe.H4, Timeframe.D1, Timeframe.W1)


def test_settings_defaults_safe(monkeypatch):
    # Verify the CODE defaults are safe, isolated from any local .env (which a
    # live operator may have flipped to DRY_RUN=false). Build Settings without
    # the env file and with the relevant env vars cleared.
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("PAPER_TRADING", raising=False)
    s = Settings(_env_file=None)
    assert s.dry_run is True
    assert s.paper_trading is True
    assert 0.0 < s.kelly_fraction_cap <= 1.0


def test_runtime_settings_loadable():
    # The cached runtime settings (from .env if present) must at least parse.
    s = get_settings()
    assert 0.0 < s.kelly_fraction_cap <= 1.0


def test_default_entry_strategy_is_oversold_bounce():
    # Walk-forward evidence (2026-08-21/08-25/09-10) picked oversold_bounce as
    # the best entry (+18.1% mean vs dip_buy +11.6%). Lock the code default so
    # a regression can't silently revert to the weaker dip_buy entry.
    s = Settings(_env_file=None)
    assert s.entry_strategy == "oversold_bounce"


def test_drawdown_breaker_default_tightened_by_real_data(monkeypatch):
    # Tightened 0.25->0.15 (2026-08-25): a replay of 250 real live closed
    # trades never realized more than 14.34% drawdown, so 0.15 gives a real
    # protective margin at zero historical cost (scripts/drawdown_threshold_sweep.py).
    monkeypatch.delenv("DRAWDOWN_CIRCUIT_BREAKER_PCT", raising=False)
    s = Settings(_env_file=None)
    assert s.drawdown_circuit_breaker_pct == 0.15


def test_spread_gate_settings_can_be_relaxed(monkeypatch):
    monkeypatch.setenv("ROLLBACK_MAX_SPREAD_PCT", "0.0030")
    monkeypatch.setenv("AGGRESSIVE_MAX_SPREAD_PCT", "0.0030")
    s = Settings(_env_file=None)
    assert s.rollback_max_spread_pct == 0.0030
    assert s.aggressive_max_spread_pct == 0.0030


def test_market_regime_gate_can_be_disabled(monkeypatch):
    monkeypatch.setenv("MARKET_REGIME_GATE_ENABLED", "false")
    s = Settings(_env_file=None)
    assert s.market_regime_gate_enabled is False


def test_emergency_halt_can_be_disabled(monkeypatch):
    monkeypatch.setenv("EMERGENCY_HALT_ENABLED", "false")
    s = Settings(_env_file=None)
    assert s.emergency_halt_enabled is False


def test_execution_defaults_are_more_permissive():
    s = Settings(_env_file=None)
    assert s.ml_gate_enabled is True
    assert s.live_buys_enabled is False
    # Position caps reverted 50->12 (2026-09-29): the 50-cap widening dropped
    # live win-rate ~95%->~69% by filling low-quality slots past the top ~12;
    # locked in code so an env reset can't silently re-widen. Field le=50.
    assert s.max_open_positions == 12
    assert s.rollback_max_open_positions == 12
    assert s.aggressive_max_open_positions == 12


def test_authoritative_database_path_isolated_by_mode(tmp_path, monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("LIVE_MODE", raising=False)
    monkeypatch.delenv("PAPER_TRADING", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)
    live = Settings(_env_file=None, data_cache_dir=tmp_path, trading_mode="live")
    paper = Settings(_env_file=None, data_cache_dir=tmp_path, trading_mode="simulation")

    assert live.trading_database_path == (tmp_path / "trading.db").resolve()
    assert paper.trading_database_path == (tmp_path / "simulation" / "trading.db").resolve()


def test_live_mode_forces_live_flags():
    s = Settings(_env_file=None, live_mode=True)
    assert s.live_mode is True
    assert s.paper_trading is False
    assert s.dry_run is False


def test_live_mode_from_env_forces_live(monkeypatch):
    monkeypatch.setenv("LIVE_MODE", "true")
    monkeypatch.setenv("PAPER_TRADING", "false")
    monkeypatch.setenv("DRY_RUN", "false")
    s = Settings(_env_file=None)
    assert s.live_mode is True
    assert s.paper_trading is False
    assert s.dry_run is False


def test_conflicting_modes_fail_closed():
    import pytest

    with pytest.raises(ValueError, match="Conflicting legacy"):
        Settings(_env_file=None, live_mode=True, paper_trading=True, dry_run=True)
    with pytest.raises(ValueError, match="conflicts"):
        Settings(_env_file=None, trading_mode="simulation", live_mode=True)
    with pytest.raises(ValueError, match="migration"):
        Settings(_env_file=None, live_mode=False, paper_trading=False, dry_run=True)


def test_authoritative_mode_derives_compatibility_flags():
    for mode, live in (("live", True), ("simulation", False)):
        settings = Settings(_env_file=None, trading_mode=mode)
        assert settings.live_mode is live
        assert settings.paper_trading is not live
        assert settings.dry_run is not live
        assert settings.ledger_mode == ("live" if live else "paper")


def test_live_mode_does_not_disable_ml_gate(monkeypatch):
    # LIVE_MODE must only switch execution mode (paper/dry_run off) — it must
    # never silently disable an independently-configured risk/quality gate.
    monkeypatch.setenv("LIVE_MODE", "true")
    monkeypatch.setenv("ML_GATE_ENABLED", "true")
    s = Settings(_env_file=None)
    assert s.live_mode is True
    assert s.ml_gate_enabled is True


def test_live_mode_does_not_relax_risk_caps(monkeypatch):
    # LIVE_MODE must not widen any position/exposure cap — each is controlled
    # solely by its own setting, live or not. Every cap is set to an explicit
    # non-default value so this guards the invariant independently of whatever
    # the code defaults happen to be (they were silently coupled before, and a
    # later default bump 10->50 broke this test without any behavior change).
    monkeypatch.setenv("LIVE_MODE", "true")
    monkeypatch.setenv("MAX_OPEN_POSITIONS", "5")
    monkeypatch.setenv("AGGRESSIVE_MAX_OPEN_POSITIONS", "7")
    monkeypatch.setenv("ROLLBACK_MAX_OPEN_POSITIONS", "6")
    monkeypatch.setenv("MAX_LONG_EXPOSURE_PCT", "0.60")
    s = Settings(_env_file=None)
    assert s.live_mode is True
    assert s.max_open_positions == 5
    assert s.aggressive_max_open_positions == 7
    assert s.rollback_max_open_positions == 6
    assert s.max_long_exposure_pct == 0.60


def test_live_mode_does_not_change_regime_or_loss_controls(monkeypatch):
    monkeypatch.setenv("LIVE_MODE", "true")
    monkeypatch.setenv("MARKET_REGIME_GATE_ENABLED", "false")
    monkeypatch.setenv("DRAWDOWN_CIRCUIT_BREAKER_PCT", "0.15")
    monkeypatch.setenv("DAILY_LOSS_LIMIT_ENABLED", "true")
    s = Settings(_env_file=None)
    assert s.market_regime_gate_enabled is False
    assert s.drawdown_circuit_breaker_pct == 0.15
    assert s.daily_loss_limit_enabled is True


def test_win_rate_locked_defaults_pass_without_guardrail_warnings(caplog):
    import logging

    with caplog.at_level(logging.CRITICAL, logger="app.config"):
        s = Settings(_env_file=None)
    assert "WIN-RATE GUARDRAIL OVERRIDDEN" not in caplog.text
    assert (s.universe_size, s.final_pairlist_size) == (75, 50)
    assert (s.max_open_positions, s.aggressive_max_open_positions, s.rollback_max_open_positions) == (12, 12, 12)
    assert s.stop_loss_pct >= 0.04 and s.atr_stop_min_pct >= 0.04
    assert s.mean_reversion_exit_enabled is False
    assert s.profitstream_score_threshold == 80
    assert s.trend_filter_enabled and not s.trend_gate_bypass_enabled
    assert not s.profitstream_trend_soft_penalty
    assert s.btc_alignment_hard_gate and s.pullback_require_candidate_confirmation


def test_widening_a_win_rate_guardrail_is_logged_loudly(caplog):
    import logging

    with caplog.at_level(logging.CRITICAL, logger="app.config"):
        Settings(
            _env_file=None, universe_size=200, final_pairlist_size=100,
            aggressive_max_open_positions=50, stop_loss_pct=0.015,
            mean_reversion_exit_enabled=True,
        )
    for name in ("universe_size", "final_pairlist_size", "aggressive_max_open_positions",
                 "stop_loss_pct", "mean_reversion_exit_enabled"):
        assert f"WIN-RATE GUARDRAIL OVERRIDDEN: {name}=" in caplog.text


def test_env_example_matches_code_defaults():
    """.env.example is what operators copy to the droplet: every active setting
    that maps to a Settings field must equal the code default, so a fresh
    deploy can never silently widen a guardrail or loosen a spread cap."""
    import re
    from pathlib import Path

    from pydantic import SecretStr

    example = Path(__file__).resolve().parent.parent / ".env.example"
    checked = 0
    for line in example.read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if not m or m.group(1).lower() not in Settings.model_fields:
            continue
        name = m.group(1).lower()
        parsed = getattr(Settings(_env_file=None, **{name: m.group(2)}), name)
        expected = Settings.model_fields[name].default
        if isinstance(parsed, SecretStr):
            parsed = parsed.get_secret_value()
        if isinstance(expected, SecretStr):
            expected = expected.get_secret_value()
        assert parsed == expected, f".env.example {name}={m.group(2)} != code default"
        checked += 1
    assert checked > 20
