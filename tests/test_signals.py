from collections import Counter

from app.config import Timeframe
from app.signals import EntryStatus, Signal, SignalAction, SignalAggregator


def _sig(agent: str, sym: str, tf: Timeframe, action: SignalAction, conf: float) -> Signal:
    return Signal(agent=agent, symbol=sym, timeframe=tf, action=action, confidence=conf)


def test_aggregator_picks_majority_weighted():
    sigs = [
        _sig("a", "BTCUSDT", Timeframe.H1, SignalAction.BUY, 0.9),
        _sig("b", "BTCUSDT", Timeframe.W1, SignalAction.SELL, 0.6),  # weekly weight 4x
    ]
    out = SignalAggregator().aggregate(sigs)
    assert out["BTCUSDT"].action is SignalAction.SELL


def test_aggregator_groups_by_symbol():
    sigs = [
        _sig("a", "BTCUSDT", Timeframe.D1, SignalAction.BUY, 0.5),
        _sig("a", "ETHUSDT", Timeframe.D1, SignalAction.SELL, 0.5),
    ]
    out = SignalAggregator().aggregate(sigs)
    assert Counter(s.action for s in out.values()) == Counter(
        {SignalAction.BUY: 1, SignalAction.SELL: 1}
    )


def test_aggregator_preserves_buy_confirmation_only_for_confirmed_buy_votes():
    confirmed = Signal(
        agent="profitstream_strategy",
        symbol="BTCUSDT",
        timeframe=Timeframe.D1,
        action=SignalAction.BUY,
        confidence=0.9,
        entry_status=EntryStatus.BUY_CONFIRMED,
    )
    assert SignalAggregator().aggregate([confirmed])["BTCUSDT"].entry_status is EntryStatus.BUY_CONFIRMED

    unvalidated = _sig("trend_follower", "BTCUSDT", Timeframe.H1, SignalAction.BUY, 0.1)
    mixed = SignalAggregator().aggregate([confirmed, unvalidated])["BTCUSDT"]
    assert mixed.action is SignalAction.BUY
    assert mixed.entry_status is EntryStatus.NOT_VALIDATED
