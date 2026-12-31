from __future__ import annotations

import asyncio
import time

import pytest

from app.exchange.client import _request_weight
from app.exchange.rate_limiter import RateLimiter
from app.exchange.rate_limiter import _retry_after_seconds


def test_request_weights_cover_klines_limits():
    assert _request_weight("klines", {"limit": 100}) == 1
    assert _request_weight("klines", {"limit": 500}) == 2
    assert _request_weight("klines", {"limit": 1000}) == 5
    assert _request_weight("klines", {"limit": 5000}) == 10
    with pytest.raises(ValueError, match="positive integer"):
        _request_weight("klines", {"limit": True})
    with pytest.raises(ValueError, match="exchange maximum"):
        _request_weight("klines", {"limit": 5001})


def test_retry_after_seconds_accepts_header_or_http_date():
    assert _retry_after_seconds("0.25") == 0.25
    assert _retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT") is not None


@pytest.mark.asyncio
async def test_weight_budget_resets_after_its_rolling_window():
    limiter = RateLimiter(rate=100, per=1, weight_limit=2, weight_window=0.01)

    await limiter.acquire(weight=2)
    started = time.monotonic()
    await limiter.acquire(weight=1)

    assert time.monotonic() - started >= 0.005
    assert limiter.weight_used == 1


@pytest.mark.asyncio
async def test_retry_retries_only_http_429_and_propagates_final_error(monkeypatch):
    limiter = RateLimiter(rate=100, per=1)
    monkeypatch.setattr("app.exchange.rate_limiter.asyncio.sleep", _no_wait)
    calls = 0

    async def retry_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise type("RateLimitError", (Exception,), {"status_code": 429})()
        return "ok"

    assert await limiter.run_with_retries(retry_once) == "ok"
    assert calls == 2

    async def fail_otherwise():
        raise type("ExchangeError", (Exception,), {"status_code": 500})("failed")

    with pytest.raises(Exception, match="failed"):
        await limiter.run_with_retries(fail_otherwise)


@pytest.mark.asyncio
async def test_retry_retries_transport_errors_but_not_other_failures(monkeypatch):
    limiter = RateLimiter(rate=100, per=1)
    monkeypatch.setattr("app.exchange.rate_limiter.asyncio.sleep", _no_wait)
    calls = 0

    async def reset_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("connection reset by peer")
        return "ok"

    assert await limiter.run_with_retries(reset_once) == "ok"
    assert calls == 2

    calls = 0

    async def always_down():
        nonlocal calls
        calls += 1
        raise TimeoutError("read timed out")

    with pytest.raises(TimeoutError):
        await limiter.run_with_retries(always_down)
    assert calls == 3

    calls = 0

    async def invalid():
        nonlocal calls
        calls += 1
        raise ValueError("bad payload")

    with pytest.raises(ValueError):
        await limiter.run_with_retries(invalid)
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_uses_retry_after_header(monkeypatch):
    limiter = RateLimiter(rate=100, per=1)
    delays: list[float] = []

    async def capture(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr("app.exchange.rate_limiter.asyncio.sleep", capture)
    calls = 0

    async def retry_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise type(
                "RateLimitError",
                (Exception,),
                {"status_code": 429, "headers": {"Retry-After": "0.25"}},
            )()
        return "ok"

    assert await limiter.run_with_retries(retry_once) == "ok"
    assert delays == [0.25]


async def _no_wait(_delay: float) -> None:
    return None


@pytest.mark.asyncio
async def test_exchange_client_limits_all_calls_but_retries_only_reads(monkeypatch):
    from app.exchange import client as client_module

    calls: list[tuple[str, int]] = []

    class Limiter:
        async def acquire(self, weight=1):
            calls.append(("acquire", weight))

        async def run_with_retries(self, func, *args, weight=1, **kwargs):
            calls.append(("retry", weight))
            return await func(*args, **kwargs)

    monkeypatch.setattr(client_module, "exchange_rate_limiter", Limiter())
    client = client_module.BinanceUSClient.__new__(client_module.BinanceUSClient)

    assert await client._api_call(
        "my_trades",
        lambda **_kwargs: [],
        symbol="BTCUSDT",
        orderId=7,
    ) == []
    assert await client._api_call(
        "place_order",
        lambda **_kwargs: {"status": "NEW"},
        symbol="BTCUSDT",
        side="BUY",
        newClientOrderId="ctm-id",
    ) == {"status": "NEW"}

    assert calls == [("retry", 5), ("acquire", 1)]
