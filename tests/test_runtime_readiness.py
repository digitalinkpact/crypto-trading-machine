from __future__ import annotations

import fcntl
import asyncio
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Response

from app.api import routes
from app.exchange.ws_stream import LivePriceCache
from app.main import _app_lifespan, _process_lock, app


@pytest.fixture
def ready(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    monitor = {
        "timestamp": now, "rest_alive": True, "binance_alive": True,
        "scheduler_alive": True, "risk_loop_alive": True, "trade_loop_alive": True,
    }
    routes.storage.kv_set("health_status", monitor)
    routes.storage.kv_set("autopilot_last_completed_tick", now)
    ws = {
        "enabled": True, "connected": True, "last_msg_age_s": 1,
        "last_update_at": now, "reconnect_attempts": 2,
    }
    monkeypatch.setattr(routes.live_prices, "status", lambda: ws)
    monkeypatch.setattr(routes.autopilot.state, "running", True)
    return monitor, ws


async def test_readiness_reports_safe_mode_and_fresh_dependencies(ready):
    response = Response()
    body = await routes.health(response)
    assert response.status_code == 200
    assert body["status"] == "ok"
    assert body["binance_rest_healthy"] and body["price_fresh"]
    assert body["paper_trading"] and body["dry_run"] and not body["live_mode"]
    assert body["last_successful_evaluation_at"] is not None
    assert body["websocket_reconnect_attempts"] == 2


@pytest.mark.parametrize(
    "failure", ["rest", "stale", "disconnected", "monitor_stale", "database", "scheduler", "risk_loop"]
)
async def test_readiness_fails_closed_without_leaking_errors(ready, monkeypatch, failure):
    monitor, ws = ready
    if failure == "rest":
        monitor["rest_alive"] = False
    elif failure == "stale":
        ws["last_msg_age_s"] = 9999
    elif failure == "disconnected":
        ws["connected"] = False
    elif failure == "monitor_stale":
        monitor["timestamp"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    elif failure == "database":
        monkeypatch.setattr(routes.storage, "kv_set", Mock(side_effect=RuntimeError("secret-value")))
    elif failure == "scheduler":
        monitor["scheduler_alive"] = False
    elif failure == "risk_loop":
        monitor["risk_loop_alive"] = False
    if failure not in {"database", "stale", "disconnected"}:
        routes.storage.kv_set("health_status", monitor)
    response = Response()
    body = await routes.health(response)
    assert response.status_code == 503
    assert body["status"] == "degraded"
    assert body["process_alive"] is True
    assert "secret-value" not in str(body)


def test_invalid_websocket_frames_do_not_refresh_market_data():
    cache = LivePriceCache()
    now_ms = int(time.time() * 1000)
    for frame in ('[]', f'{{"s":"BTCUSDT","c":"NaN","E":{now_ms}}}', '{"x":1}',
                  '{"s":"BTCUSDT","c":"1"}',  # no exchange event time
                  f'{{"s":"BTCUSDT","c":"1","E":{now_ms - 3_600_000}}}',  # delayed
                  f'{{"s":"BTCUSDT","c":"1","E":{now_ms + 60_000}}}'):  # future
        cache._ingest(frame)
    assert cache.status()["last_update_at"] is None
    assert cache.get_fresh("BTCUSDT") is None
    cache._ingest(f'{{"s":"BTCUSDT","c":"2","E":{now_ms}}}')
    cache._ingest(f'{{"s":"BTCUSDT","c":"1","E":{now_ms - 1000}}}')  # out of order
    assert cache.status()["last_update_at"] is not None
    assert cache.get_fresh("BTCUSDT") == Decimal("2")


@pytest.mark.asyncio
async def test_silent_websocket_reconnects(monkeypatch):
    settings = SimpleNamespace(binance_ws_url="wss://stream.binance.us:9443", live_price_enabled=True,
                               live_price_max_age_seconds=0.05)
    cache = LivePriceCache(settings)
    connects = 0

    class SilentSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def recv(self):
            await asyncio.sleep(3600)

    def connect(*args, **kwargs):
        nonlocal connects
        connects += 1
        if connects >= 2:
            cache._running = False
        return SilentSocket()

    monkeypatch.setattr("app.exchange.ws_stream.websockets.connect", connect)
    cache._running = True
    await asyncio.wait_for(cache._run(), timeout=5)
    assert connects == 2
    assert cache.status()["reconnect_attempts"] == 1
    assert cache.connected is False


def test_process_lock_blocks_other_process_and_releases(tmp_path):
    lock_path = tmp_path / ".crypto-bot.lock"
    script = (
        "import fcntl,sys; f=open(sys.argv[1], 'a'); "
        "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)"
    )
    with _process_lock(tmp_path):
        assert subprocess.run([sys.executable, "-c", script, str(lock_path)], capture_output=True).returncode != 0
        with pytest.raises(RuntimeError, match="another crypto-bot"):
            with _process_lock(tmp_path):
                pass
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_systemd_signal_gracefully_stops_uvicorn_repeatedly():
    unit = (Path(__file__).resolve().parents[1] / "deploy/systemd/crypto-bot.service").read_text()
    assert "KillSignal=SIGTERM" in unit.splitlines()
    for _cycle in range(3):
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "fastapi:FastAPI", "--factory",
             "--host", "127.0.0.1", "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        output = b""
        try:
            deadline = time.monotonic() + 15
            while b"Uvicorn running on" not in output and time.monotonic() < deadline:
                ready, _, _ = select.select([process.stdout], [], [], 1)
                if ready:
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    output += chunk
            assert b"Uvicorn running on" in output, output.decode(errors="replace")
            match = re.search(rb"Uvicorn running on http://127\.0\.0\.1:(\d+)", output)
            assert match is not None
            probe = (
                "import socket,sys; "
                "s=socket.create_connection(('127.0.0.1',int(sys.argv[1])),timeout=5); "
                "s.sendall(b'GET / HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n'); "
                "data=s.recv(4096); s.close(); sys.exit(0 if b'HTTP/' in data else 1)"
            )
            subprocess.run([sys.executable, "-c", probe, match.group(1).decode()], check=True, timeout=10)
            process.send_signal(signal.SIGTERM)
            remaining, _ = process.communicate(timeout=15)
            output += remaining
            assert process.returncode == -signal.SIGTERM
            assert b"Application shutdown complete" in output
            assert b"Aborted!" not in output
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


def test_actual_lifespan_sigterm_cleans_active_job_and_transaction(tmp_path):
    code = '''
import asyncio, os, sqlite3
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from app import main
import uvicorn

async def noop(*args, **kwargs):
    return None

async def job():
    connection = sqlite3.connect(os.environ["TEST_TRANSACTION_DB"])
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO changes VALUES ('uncommitted')")
        print("ACTIVE_JOB_READY", flush=True)
        await asyncio.Event().wait()
    finally:
        connection.rollback()
        connection.close()
        print("ACTIVE_JOB_CLEANED", flush=True)

scheduler = AsyncIOScheduler()
scheduler.add_job(job, "interval", seconds=0.05, id="autopilot")
for job_id in ("portfolio_reconcile", "fill_reconcile"):
    scheduler.add_job(noop, "interval", seconds=3600, id=job_id)
main.filters.load = noop
main.verify_before_trading = noop
main.startup_report = noop
main._log_price_diagnostic = noop
main.build_scheduler = lambda: scheduler
main.risk_loop.start = lambda: None
main.risk_loop.stop = noop
main.live_prices.start = lambda: None
main.live_prices.stop = noop
main.start_health_monitor = lambda scheduler: None
main.stop_health_monitor = noop
uvicorn.run(main.app, host="127.0.0.1", port=0, proxy_headers=False)
'''
    for cycle in range(2):
        runtime = tmp_path / f"cycle-{cycle}"
        runtime.mkdir()
        database = runtime / "transaction.db"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE changes(value TEXT)")
        environment = {
            **os.environ, "APP_ENV_FILE": os.devnull, "DATA_CACHE_DIR": str(runtime),
            "LIVE_BUYS_ENABLED": "false", "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "",
            "PROFITSTREAM_NO_LOG_FILE": "1", "TEST_TRANSACTION_DB": str(database),
        }
        process = subprocess.Popen(
            [sys.executable, "-c", code], env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        output = b""
        try:
            deadline = time.monotonic() + 20
            while b"ACTIVE_JOB_READY" not in output and time.monotonic() < deadline:
                ready, _, _ = select.select([process.stdout], [], [], 1)
                if ready:
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    output += chunk
            assert b"ACTIVE_JOB_READY" in output, output.decode(errors="replace")
            process.send_signal(signal.SIGTERM)
            remaining, _ = process.communicate(timeout=20)
            output += remaining
            assert process.returncode == -signal.SIGTERM
            assert b"Application shutdown complete" in output
            assert b"ACTIVE_JOB_CLEANED" in output
            assert b"Aborted!" not in output
            with sqlite3.connect(database) as connection:
                assert connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0] == 0
                connection.execute("INSERT INTO changes VALUES ('writable')")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


async def test_startup_verification_failure_never_starts_loops(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock(side_effect=RuntimeError("verification failed")))
    start = Mock()
    monkeypatch.setattr(main.live_prices, "start", start)
    with pytest.raises(RuntimeError, match="verification failed"):
        async with _app_lifespan(app):
            pytest.fail("startup must fail")
    start.assert_not_called()


async def test_scheduler_build_failure_does_not_serve_without_background_jobs(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main, "startup_report", AsyncMock())
    monkeypatch.setattr(main, "_log_price_diagnostic", AsyncMock())
    monkeypatch.setattr(
        main, "build_scheduler", Mock(side_effect=RuntimeError("scheduler unavailable"))
    )
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    monkeypatch.setattr(main.live_prices, "stop", AsyncMock())
    monkeypatch.setattr(main.risk_loop, "stop", AsyncMock())

    with pytest.raises(RuntimeError, match="scheduler unavailable"):
        async with _app_lifespan(app):
            pytest.fail("must not serve without a constructed scheduler")


async def test_scheduler_missing_fill_reconciliation_job_fails_startup(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    scheduler = SimpleNamespace(
        start=Mock(), running=False,
        get_jobs=lambda: [SimpleNamespace(id=job_id) for job_id in ("autopilot", "portfolio_reconcile")],
        shutdown=Mock(),
    )
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)

    with pytest.raises(RuntimeError, match="fill_reconcile"):
        async with _app_lifespan(app):
            pytest.fail("must not serve without fill reconciliation")

    scheduler.start.assert_not_called()


async def test_risk_worker_start_failure_aborts_before_other_background_services(monkeypatch):
    from app import main

    settings = main.get_settings().model_copy(update={"risk_loop_in_process_enabled": True})
    assert settings.risk_loop_in_process_enabled is True
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(
        main.risk_loop, "start", Mock(side_effect=RuntimeError("risk worker unavailable"))
    )
    scheduler = SimpleNamespace(
        start=Mock(), running=False,
        get_jobs=lambda: [SimpleNamespace(id=job_id) for job_id in main._REQUIRED_SCHEDULER_JOBS],
        shutdown=Mock(),
    )
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)

    with pytest.raises(RuntimeError, match="risk worker unavailable"):
        async with _app_lifespan(app):
            pytest.fail("must not serve without the configured in-process risk worker")

    main.live_prices.start.assert_not_called()
    scheduler.start.assert_not_called()


async def test_scheduler_start_failure_still_starts_internal_supervisor(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main, "startup_report", AsyncMock())
    monkeypatch.setattr(main, "_log_price_diagnostic", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    monkeypatch.setattr(main.live_prices, "stop", AsyncMock())
    monkeypatch.setattr(main.risk_loop, "stop", AsyncMock())
    scheduler = SimpleNamespace(
        start=Mock(side_effect=RuntimeError("scheduler start failed")),
        running=False,
        get_jobs=lambda: [SimpleNamespace(id=job_id) for job_id in main._REQUIRED_SCHEDULER_JOBS],
        shutdown=Mock(),
    )
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)
    start_monitor = Mock()
    stop_monitor = AsyncMock()
    monkeypatch.setattr(main, "start_health_monitor", start_monitor)
    monkeypatch.setattr(main, "stop_health_monitor", stop_monitor)

    async with _app_lifespan(app):
        pass

    start_monitor.assert_called_once_with(scheduler)


async def test_failed_monitor_start_cleans_up_started_background_services(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(main.live_prices, "stop", AsyncMock())
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    monkeypatch.setattr(main.risk_loop, "stop", AsyncMock())
    monkeypatch.setattr(main, "start_health_monitor", Mock(side_effect=RuntimeError("monitor unavailable")))
    monkeypatch.setattr(main, "stop_health_monitor", AsyncMock())
    scheduler = SimpleNamespace(
        start=Mock(), running=True, pause=Mock(), shutdown=Mock(),
        get_jobs=lambda: [SimpleNamespace(id=job_id) for job_id in main._REQUIRED_SCHEDULER_JOBS],
    )
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)

    with pytest.raises(RuntimeError, match="monitor unavailable"):
        async with _app_lifespan(app):
            pytest.fail("must not serve without the health monitor")

    scheduler.pause.assert_called_once()
    scheduler.shutdown.assert_called_once_with(wait=False)
    main.risk_loop.stop.assert_awaited_once()
    main.live_prices.stop.assert_awaited_once()
    main.stop_health_monitor.assert_awaited_once()


async def test_lifespan_shutdown_stops_background_components(monkeypatch):
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main, "startup_report", AsyncMock())
    monkeypatch.setattr(main, "_log_price_diagnostic", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    ws_stop = AsyncMock()
    risk_stop = AsyncMock()
    health_stop = AsyncMock()
    monkeypatch.setattr(main.live_prices, "stop", ws_stop)
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    monkeypatch.setattr(main.risk_loop, "stop", risk_stop)
    monkeypatch.setattr(main, "start_health_monitor", Mock())
    monkeypatch.setattr(main, "stop_health_monitor", health_stop)
    scheduler = SimpleNamespace(
        start=Mock(), running=True,
        get_jobs=lambda: [SimpleNamespace(id=job_id) for job_id in main._REQUIRED_SCHEDULER_JOBS],
        pause=Mock(), shutdown=Mock(),
    )
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)
    async with _app_lifespan(app):
        pass
    ws_stop.assert_awaited_once()
    risk_stop.assert_awaited_once()
    health_stop.assert_awaited_once()
    scheduler.pause.assert_called_once()
    scheduler.shutdown.assert_called_once_with(wait=False)


async def test_shutdown_pauses_active_scheduler_before_risk_cleanup(monkeypatch, tmp_path):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from app import main

    monkeypatch.setattr(main.filters, "load", AsyncMock())
    monkeypatch.setattr(main, "verify_before_trading", AsyncMock())
    monkeypatch.setattr(main, "startup_report", AsyncMock())
    monkeypatch.setattr(main, "_log_price_diagnostic", AsyncMock())
    monkeypatch.setattr(main.live_prices, "start", Mock())
    monkeypatch.setattr(main.live_prices, "stop", AsyncMock())
    monkeypatch.setattr(main.risk_loop, "start", Mock())
    monkeypatch.setattr(main, "start_health_monitor", Mock())
    monkeypatch.setattr(main, "stop_health_monitor", AsyncMock())
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    runs = []
    database = tmp_path / "shutdown.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE changes(value TEXT)")

    async def active_job():
        runs.append(len(runs) + 1)
        connection = sqlite3.connect(database)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO changes VALUES ('uncommitted')")
            started.set()
            await release.wait()
            raise ConnectionError("simulated exchange interruption")
        finally:
            connection.rollback()
            connection.close()
            finished.set()

    scheduler = AsyncIOScheduler()
    scheduler.add_job(active_job, "interval", seconds=0.05, id="autopilot", max_instances=3)
    for job_id in ("portfolio_reconcile", "fill_reconcile"):
        scheduler.add_job(active_job, "interval", seconds=3600, id=job_id)
    monkeypatch.setattr(main, "build_scheduler", lambda: scheduler)

    async def stop_risk():
        await asyncio.sleep(0.13)
        assert runs == [1]
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=2)

    monkeypatch.setattr(main.risk_loop, "stop", stop_risk)
    async with _app_lifespan(app):
        await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)
    assert runs == [1]
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0] == 0
        connection.execute("INSERT INTO changes VALUES ('writable')")
