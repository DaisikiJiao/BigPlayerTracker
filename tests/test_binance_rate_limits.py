from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from accdet.config import AppConfig
from accdet.providers import binance_provider as binance


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(binance, "time", SimpleNamespace(
        monotonic=lambda: clock.now,
        time=lambda: 30 + clock.now,
    ))
    return clock


@pytest.mark.parametrize("status", [429, 418])
def test_rate_limit_reaches_worker_already_waiting_for_spot_request(tmp_path, clock, monkeypatch, status):
    cfg = AppConfig(data={"cache_dir": str(tmp_path), "requests_per_second": 2, "retries": 1})
    first_sent = Event()
    waits = Queue()
    sent = []
    spot_url = binance.SPOT_API + "/api/v3/klines"

    def respond(request):
        symbol = request.url.params["symbol"]
        sent.append((symbol, clock.now))
        if symbol == "BTCUSDT":
            first_sent.set()
            assert waits.get(timeout=5) == 0.5
            return httpx.Response(status, headers={"Retry-After": "7"})
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = binance.BinanceProvider(cfg, client)
        condition = provider._limiters["api.binance.com"]._condition
        original_wait = condition.wait

        def record_wait(delay):
            waits.put(delay)
            assert original_wait(timeout=5), "等待中的线程没有收到通知"

        monkeypatch.setattr(condition, "wait", record_wait)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(provider._get, spot_url, {"symbol": "BTCUSDT"})
            assert first_sent.wait(timeout=5)
            pending = pool.submit(provider._get, spot_url, {"symbol": "ETHUSDT"})
            with pytest.raises(RuntimeError, match=f"HTTP {status}"):
                first.result(timeout=5)

            if status == 418:
                with pytest.raises(RuntimeError, match="HTTP 418"):
                    pending.result(timeout=5)
                assert sent == [("BTCUSDT", 0.0)]
            else:
                with condition:
                    clock.now = 0.5
                    condition.notify_all()
                assert waits.get(timeout=5) == 6.5
                assert sent == [("BTCUSDT", 0.0)]
                with condition:
                    clock.now = 7
                    condition.notify_all()
                assert pending.result(timeout=5) == []
                assert sent[-1] == ("ETHUSDT", 7)


def test_futures_endpoint_limits_and_spot_weight_budget(tmp_path, clock, monkeypatch):
    cfg = AppConfig(data={"cache_dir": str(tmp_path), "requests_per_second": 0})
    sent = []

    def respond(request):
        sent.append(clock.now)
        if request.url.path.endswith("/exchangeInfo"):
            return httpx.Response(200, headers={"X-MBX-USED-WEIGHT-1M": "91"}, json={"rateLimits": [
                {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 100},
            ]})
        return httpx.Response(200, json=[])

    def advance(delay):
        clock.now += delay

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = binance.BinanceProvider(cfg, client)
        for limiter in provider._limiters.values():
            monkeypatch.setattr(limiter._condition, "wait", advance)
        provider._get(binance.SPOT_API + "/api/v3/exchangeInfo")
        provider._get(binance.FUTURES_API + "/fapi/v1/fundingRate")
        provider._get(binance.FUTURES_API + "/futures/data/openInterestHist")
        provider._get(binance.FUTURES_API + "/futures/data/openInterestHist")
        provider._get(binance.FUTURES_API + "/fapi/v1/fundingInfo")
        provider._get(binance.SPOT_API + "/api/v3/klines")
    assert sent == [0.0, 0.0, 0.0, 0.4, 1.0, 31.0]


@pytest.mark.parametrize("header,expected", [
    ("15", 15.0), ("Thu, 01 Jan 1970 00:00:48 GMT", 18.0), ("Thu Jan  1 00:00:48 1970", 18.0),
    ("invalid", None), ("inf", None),
])
def test_retry_after_accepts_seconds_and_http_dates(clock, header, expected):
    assert binance._retry_after(header) == expected
