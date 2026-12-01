"""Signal types and a weighted-vote aggregator.

The aggregator fuses signals across agents and timeframes per symbol. Two
weight axes:
  - timeframe weight: higher TFs get more weight (1h<4h<1d<1w)
  - agent weight: from Settings, optionally scaled by rolling win-rate

The agent's individual confidence is then multiplied in.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from enum import Enum
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from app.config import Timeframe, get_settings


class SignalAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class EntryStatus(str, Enum):
    NOT_VALIDATED = "NOT_VALIDATED"
    BUY_SETUP = "BUY_SETUP"
    BUY_CONFIRMED = "BUY_CONFIRMED"


class Signal(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent: str
    symbol: str
    timeframe: Timeframe
    action: SignalAction
    confidence: float = Field(..., ge=0.0, le=1.0)
    entry_status: EntryStatus = EntryStatus.NOT_VALIDATED
    rationale: str = ""
    contributing_agents: tuple[str, ...] = ()
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Raw trade-quality score (0-110, see app/trading/strategy.py). Distinct
    # from `confidence` (which is clamped to [0, 1] and, for a single-voter
    # symbol, gets renormalized to 1.0 by the aggregator below) — this is the
    # un-lossy value position sizing keys off. 0 when not produced by the
    # quality-scoring strategy (e.g. legacy per-agent signals).
    quality_score: int = 0
    # Forensic metadata, set by ProfitStreamStrategy so it survives into
    # closed_trades: WHY a SELL fired (e.g. "mean_reversion_rsi_momentum",
    # "stop_loss") and what produced a BUY (e.g. "dip_buy"/"oversold_bounce"),
    # plus the scored BTC regime (-2..+2) at signal time. Empty/None when not
    # produced by ProfitStream.
    exit_reason: str = ""
    entry_strategy: str = ""
    entry_btc_regime: int | None = None
    decision_id: int | None = None


# Higher timeframes carry more weight in cross-timeframe fusion.
_TF_WEIGHT: dict[Timeframe, float] = {
    Timeframe.H1: 1.0,
    Timeframe.H4: 1.5,
    Timeframe.D1: 2.5,
    Timeframe.W1: 4.0,
}


def _agent_weight(name: str) -> float:
    s = get_settings()
    table = {
        "trend_follower":  s.agent_weight_trend_follower,
        "mean_reversion":  s.agent_weight_mean_reversion,
        "breakout":        s.agent_weight_breakout,
        "momentum":        s.agent_weight_momentum,
        "volatility":      s.agent_weight_volatility,
        "regime_overlay":  s.agent_weight_regime_overlay,
        "llm_reasoner":    s.agent_weight_llm_reasoner,
    }
    return table.get(name, 1.0)


def _adaptive_multiplier(win_rates: dict[str, float], agent: str) -> float:
    """Scale an agent's vote by its rolling win-rate. Returns 1.0 if no data."""
    if not get_settings().adaptive_agent_weights:
        return 1.0
    wr = win_rates.get(agent)
    if wr is None:
        return 1.0
    # Map win_rate ∈ [0, 1] → multiplier ∈ [0.5, 1.5].
    return max(0.5, min(1.5, 0.5 + wr))


def _load_win_rates() -> dict[str, float]:
    # Lazy import — storage imports config and we want zero cycles.
    if not get_settings().adaptive_agent_weights:
        return {}
    try:
        from app.storage import storage
        return storage.agent_win_rates(min_trades=5)
    except Exception as e:  # noqa: BLE001
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Trade execution failure: %s", e)
        return {}


class SignalAggregator:
    """Fuses signals per symbol via weighted confidence voting."""

    def aggregate(self, signals: Iterable[Signal]) -> dict[str, Signal]:
        win_rates = _load_win_rates()

        scores: dict[str, dict[SignalAction, float]] = defaultdict(
            lambda: {SignalAction.BUY: 0.0, SignalAction.SELL: 0.0, SignalAction.HOLD: 0.0}
        )
        rationales: dict[str, list[str]] = defaultdict(list)
        contribs: dict[str, dict[SignalAction, set[str]]] = defaultdict(
            lambda: {SignalAction.BUY: set(), SignalAction.SELL: set(), SignalAction.HOLD: set()}
        )
        buy_entry_statuses: dict[str, list[EntryStatus]] = defaultdict(list)
        for s in signals:
            tf_w = _TF_WEIGHT.get(s.timeframe, 1.0)
            agent_w = _agent_weight(s.agent)
            adapt = _adaptive_multiplier(win_rates, s.agent)
            w = tf_w * agent_w * adapt * s.confidence
            scores[s.symbol][s.action] += w
            contribs[s.symbol][s.action].add(s.agent)
            if s.action == SignalAction.BUY:
                buy_entry_statuses[s.symbol].append(s.entry_status)
            if s.rationale:
                rationales[s.symbol].append(f"[{s.agent}/{s.timeframe.value}] {s.rationale}")

        result: dict[str, Signal] = {}
        for symbol, votes in scores.items():
            action = max(votes, key=votes.__getitem__)
            total = sum(votes.values()) or 1.0
            confidence = min(votes[action] / total, 1.0)
            result[symbol] = Signal(
                agent="aggregator",
                symbol=symbol,
                timeframe=Timeframe.D1,
                action=action,
                confidence=confidence,
                entry_status=(
                    EntryStatus.BUY_CONFIRMED
                    if action == SignalAction.BUY
                    and buy_entry_statuses[symbol]
                    and all(
                        status == EntryStatus.BUY_CONFIRMED
                        for status in buy_entry_statuses[symbol]
                    )
                    else EntryStatus.NOT_VALIDATED
                ),
                rationale=" | ".join(rationales[symbol]),
                contributing_agents=tuple(sorted(contribs[symbol][action])),
            )
        return result
