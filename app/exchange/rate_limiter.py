"""Shared request and request-weight limiting for the Binance.US client."""
from __future__ import annotations

import asyncio
import time
import threading
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable

from app.config import get_settings
from app.logging_setup import get_logger
from app.exchange.telemetry import exchange_telemetry

log = get_logger(__name__)


def _retry_after_seconds(value: Any) -> float | None:
    if value is None:
        return None
    try:
        delay = float(value)
        return max(0.0, delay) if delay >= 0 else None
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (parsed.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds())


class RateLimiter:
    def __init__(
        self,
        rate: int,
        per: float,
        weight_limit: int = 1200,
        weight_window: float = 60.0,
    ) -> None:
        if rate <= 0 or per <= 0 or weight_limit <= 0 or weight_window <= 0:
            raise ValueError("rate-limit values must be positive")
        self.rate = rate
        self.per = per
        self.tokens = float(rate)
        self.updated = time.monotonic()
        self.lock = threading.Lock()
        self.weight_limit = weight_limit
        self.weight_window = weight_window
        self.weight_used = 0
        self.queue: deque[tuple[float, int]] = deque()

    async def acquire(self, weight: int = 1) -> None:
        if weight <= 0 or weight > self.weight_limit:
            raise ValueError("request weight must be within the configured weight limit")

        refill_rate = self.rate / self.per
        while True:
            with self.lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.updated)
                self.tokens = min(float(self.rate), self.tokens + elapsed * refill_rate)
                self.updated = now

                while self.queue and now - self.queue[0][0] >= self.weight_window:
                    _, expired_weight = self.queue.popleft()
                    self.weight_used -= expired_weight

                request_wait = max(0.0, (1.0 - self.tokens) / refill_rate)
                weight_wait = 0.0
                if self.weight_used + weight > self.weight_limit:
                    weight_wait = max(0.0, self.queue[0][0] + self.weight_window - now)

                if request_wait == 0.0 and weight_wait == 0.0:
                    self.tokens -= 1.0
                    self.weight_used += weight
                    self.queue.append((now, weight))
                    return

                delay = max(request_wait, weight_wait, 0.001)
            await asyncio.sleep(delay)

    async def reset_weight(self) -> None:
        with self.lock:
            self.weight_used = 0
            self.queue.clear()

    async def run_with_retries(
        self,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        weight: int = 1,
        **kwargs: Any,
    ) -> Any:
        settings = get_settings()
        attempts = settings.api_retry_attempts
        backoff_base = settings.api_retry_backoff_base
        for attempt in range(attempts):
            await self.acquire(weight)
            try:
                return await func(*args, **kwargs)
            except Exception as exc:
                response = getattr(exc, "response", None)
                status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
                # Transport failures (connection reset, DNS, timeout) carry no
                # HTTP response; the HTTP client raises them as OSError
                # subclasses. Callers only route idempotent reads here.
                transport = status is None and isinstance(exc, OSError)
                if status != 429 and not transport:
                    raise
                if attempt + 1 == attempts:
                    raise

                headers = getattr(response, "headers", None) or getattr(exc, "headers", None) or {}
                retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
                delay = _retry_after_seconds(retry_after)
                if delay is None:
                    delay = backoff_base ** attempt

                exchange_telemetry.record_retry()
                log.warning(
                    "Binance.US %s; retrying in %s seconds (attempt %s/%s)",
                    f"transport error ({type(exc).__name__})" if transport else "rate limit hit (429)",
                    delay,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(delay)
        raise RuntimeError("API call failed without an exchange response")
