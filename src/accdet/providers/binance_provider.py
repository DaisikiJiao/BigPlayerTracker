"""Binance 现货 K 线 + 合约上线日 + CoinGecko 市值。

Binance K 线自带 taker_buy_quote（主动买入成交额），正好用于净流入代理：
    net = 2 * taker_buy_quote - quote_volume
ccxt 的统一 OHLCV 接口不返回这个字段，所以这里直接调用 Binance 公共 REST。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pandas as pd

from ..config import AppConfig
from .base import normalize_ohlcv

log = logging.getLogger(__name__)

SPOT_API = "https://api.binance.com"
FUTURES_API = "https://fapi.binance.com"
PRODUCTS_API = "https://www.binance.com/bapi/asset/v2/public/asset-service/product/get-products"
COINGECKO_API = "https://api.coingecko.com/api/v3"
KLINE_LIMIT = 1000
COINGECKO_PER_PAGE = 250
FUTURES_REQUEST_INTERVALS = {
    # fundingRate 和 fundingInfo 共享每 IP 500 次 / 5 分钟。
    "/fapi/v1/fundingRate": ("funding", 1.0),
    "/fapi/v1/fundingInfo": ("funding", 1.0),
    # 历史持仓量有独立的每 IP 1000 次 / 5 分钟限额。
    "/futures/data/openInterestHist": ("open_interest", 0.4),
}


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def last_complete_day() -> date:
    return utc_today() - timedelta(days=1)


class RateLimiter:
    def __init__(self, per_second: float):
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self._condition = threading.Condition()
        self._next = 0.0
        self._next_by_bucket: dict[str, float] = {}
        self._paused_until = 0.0
        self._stop_reason: str | None = None

    def wait(self, bucket: str = "", bucket_interval: float = 0.0) -> None:
        with self._condition:
            while True:
                if self._stop_reason:
                    raise RuntimeError(self._stop_reason)
                now = time.monotonic()
                delay = max(self._next, self._paused_until, self._next_by_bucket.get(bucket, 0.0)) - now
                if delay <= 0:
                    self._next = now + self.interval
                    if bucket:
                        self._next_by_bucket[bucket] = now + bucket_interval
                    return
                self._condition.wait(delay)

    def pause(self, seconds: float) -> None:
        with self._condition:
            self._paused_until = max(self._paused_until, time.monotonic() + seconds)

    def stop(self, reason: str) -> None:
        with self._condition:
            self._stop_reason = reason
            self._condition.notify_all()


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = retry_at.timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            return None
    return max(0.0, seconds) if isfinite(seconds) else None


class BinanceProvider:
    def __init__(self, cfg: AppConfig, client: httpx.Client | None = None):
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=cfg.data.timeout_s, headers={"User-Agent": "accdet/0.1"})
        self._limiters = {urlsplit(api).netloc: RateLimiter(cfg.data.requests_per_second)
                          for api in (SPOT_API, FUTURES_API, PRODUCTS_API)}
        self._limiters[urlsplit(COINGECKO_API).netloc] = RateLimiter(0)
        self._minute_limits: dict[str, int] = {}
        self.cache_dir = Path(cfg.data.cache_dir)
        (self.cache_dir / "ohlcv").mkdir(parents=True, exist_ok=True)
        self._mcap: dict[str, float] | None = None
        self._futures: dict[str, date] | None = None
        self._meta_lock = threading.Lock()
        self.notes: list[str] = []

    # ---------------- HTTP ----------------
    def _get(self, url: str, params: dict | None = None):
        last_err: Exception | None = None
        attempts = self.cfg.data.retries
        parsed = urlsplit(url)
        host = parsed.netloc
        limiter = self._limiters[host]
        bucket, interval = FUTURES_REQUEST_INTERVALS.get(parsed.path, ("", 0.0))
        target = f"{url} {params['symbol']}" if params and "symbol" in params else url
        for attempt in range(attempts):
            limiter.wait(bucket, interval)
            log.debug("请求 %s，第 %d/%d 次", target, attempt + 1, attempts)
            try:
                r = self.client.get(url, params=params)
                if r.status_code == 418:
                    wait = _retry_after(r.headers.get("Retry-After"))
                    reason = f"{host} 返回 HTTP 418，已停止本次运行对该主机的请求"
                    if wait is not None:
                        reason += f"（Retry-After {wait:.1f} 秒）"
                    limiter.stop(reason)
                    log.warning("%s", reason)
                    raise RuntimeError(reason)
                if r.status_code == 429:
                    wait = _retry_after(r.headers.get("Retry-After"))
                    if wait is None:
                        if host == urlsplit(COINGECKO_API).netloc:
                            wait = 2 ** (attempt + 2)
                        else:
                            wait = 300 if bucket else 60
                    wait = max(1.0, wait)
                    limiter.pause(wait)
                    last_err = RuntimeError(f"HTTP 429 限流，{host} 冷却 {wait:.1f} 秒")
                    log.warning("%s（第 %d/%d 次）：%s", target, attempt + 1, attempts, last_err)
                    continue
                r.raise_for_status()
                data = r.json()
                self._observe_weight(host, parsed.path, r, data)
                return data
            except httpx.HTTPStatusError as e:
                last_err = e
                if e.response.status_code < 500 and e.response.status_code != 408:
                    break
            except (httpx.RequestError, ValueError) as e:
                last_err = e
            if attempt + 1 < attempts:
                delay = 2 ** attempt
                log.warning("请求 %s 失败（第 %d/%d 次），等待 %d 秒：%s",
                            target, attempt + 1, attempts, delay, last_err)
                time.sleep(delay)
        raise RuntimeError(f"请求失败 {url} {params}: {last_err}")

    def _observe_weight(self, host: str, path: str, response: httpx.Response, data) -> None:
        if path.endswith("/exchangeInfo") and isinstance(data, dict):
            for rule in data.get("rateLimits") or []:
                if (rule.get("rateLimitType") == "REQUEST_WEIGHT" and rule.get("interval") == "MINUTE"
                        and rule.get("intervalNum") == 1 and isinstance(rule.get("limit"), int)):
                    self._minute_limits[host] = rule["limit"]
                    break
        limit = self._minute_limits.get(host)
        used = response.headers.get("X-MBX-USED-WEIGHT-1M", "")
        if limit and used.isdecimal() and int(used) >= limit * 0.9:
            wait = 61 - time.time() % 60  # 跨过下一分钟整点后再发请求
            self._limiters[host].pause(wait)
            log.debug("%s 已使用 %s/%d 每分钟请求权重，冷却 %.1f 秒", host, used, limit, wait)

    # ---------------- universe ----------------
    def list_symbols(self) -> list[dict]:
        """返回 [{symbol, base, quote, quote_volume_24h}]，按 24h 成交额降序。"""
        u = self.cfg.universe
        log.info("读取 Binance 现货交易对列表")
        info = self._get(f"{SPOT_API}/api/v3/exchangeInfo", {"permissions": "SPOT"})
        log.info("读取 Binance 现货 24 小时成交额")
        tickers = {t["symbol"]: t for t in self._get(f"{SPOT_API}/api/v3/ticker/24hr")}
        excluded = {b.upper() for b in u.exclude_bases}
        tagged = self._symbols_with_tags(set(u.exclude_tags)) if u.exclude_tags else set()
        out = []
        for s in info["symbols"]:
            if s.get("status") != "TRADING" or s.get("quoteAsset") != u.quote:
                continue
            if s["symbol"] in tagged:
                continue
            base = s["baseAsset"].upper()
            if base in excluded or any(base.endswith(x) and base != x for x in u.exclude_suffixes):
                continue
            t = tickers.get(s["symbol"])
            qv = float(t["quoteVolume"]) if t else 0.0
            if qv < u.min_quote_volume_24h:
                continue
            out.append({"symbol": f"{base}/{u.quote}", "base": base, "quote": u.quote, "quote_volume_24h": qv})
        out.sort(key=lambda x: -x["quote_volume_24h"])
        return out

    def _symbols_with_tags(self, tags: set[str]) -> set[str]:
        """Binance 网页产品接口里的标签，例如 bStocks（代币化股票/ETF，不适用吸筹模型）。"""
        log.info("读取 Binance 产品标签用于币池过滤")
        try:
            data = self._get(PRODUCTS_API, {"includeEtf": "true"}).get("data") or []
        except Exception as e:  # noqa: BLE001
            log.warning("产品标签获取失败: %s", e)
            self.notes.append(f"Binance 产品标签获取失败，未能排除 {sorted(tags)} 类资产")
            return set()
        return {p["s"] for p in data if tags & set(p.get("tags") or [])}

    # ---------------- OHLCV ----------------
    @staticmethod
    def _raw(symbol: str) -> str:
        return symbol.replace("/", "").upper()

    def _cache_path(self, symbol: str, interval: str) -> Path:
        return self.cache_dir / "ohlcv" / f"{self._raw(symbol)}_{interval}.csv"

    def get_ohlcv(self, symbol: str, interval: str, start: date, end: date) -> pd.DataFrame:
        path = self._cache_path(symbol, interval)
        need_until = min(end, last_complete_day())
        df: pd.DataFrame | None = None
        if path.exists():
            cached = normalize_ohlcv(pd.read_csv(path))
            if len(cached) and cached["ts"].iloc[-1].date() >= need_until and cached["ts"].iloc[0].date() <= start:
                df = cached
        if df is None:
            log.debug("从 Binance 获取 %s %s K 线（%s 至 %s）", symbol, interval, start, need_until)
            df = self._fetch_klines(symbol, interval, start, need_until)
            if len(df):
                df.to_csv(path, index=False)
        else:
            log.debug("从本地缓存读取 %s %s K 线", symbol, interval)
        mask = (df["ts"] >= pd.Timestamp(start)) & (df["ts"] <= pd.Timestamp(end))
        return df.loc[mask].reset_index(drop=True)

    def _fetch_klines(self, symbol: str, interval: str, start: date, end: date) -> pd.DataFrame:
        start_ms = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp() * 1000)
        end_dt = datetime(end.year, end.month, end.day, tzinfo=timezone.utc) + timedelta(days=1)
        end_ms = int(end_dt.timestamp() * 1000) - 1
        rows: list[list] = []
        cursor = start_ms
        while cursor <= end_ms:
            batch = self._get(f"{SPOT_API}/api/v3/klines", {
                "symbol": self._raw(symbol), "interval": interval,
                "startTime": cursor, "endTime": end_ms, "limit": KLINE_LIMIT,
            })
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < KLINE_LIMIT:
                break
            cursor = int(batch[-1][0]) + 1
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        rows = [r for r in rows if int(r[6]) < now_ms]  # 只保留已收盘 K 线
        df = pd.DataFrame({
            "ts": pd.to_datetime([int(r[0]) for r in rows], unit="ms"),
            "open": [r[1] for r in rows], "high": [r[2] for r in rows], "low": [r[3] for r in rows],
            "close": [r[4] for r in rows], "volume": [r[5] for r in rows],
            "quote_volume": [r[7] for r in rows], "taker_buy_quote": [r[10] for r in rows],
        })
        return normalize_ohlcv(df)

    # ---------------- market cap ----------------
    def get_market_cap(self, symbol: str) -> float | None:
        with self._meta_lock:
            if self._mcap is None:
                self._mcap = self._load_market_caps()
        return self._mcap.get(symbol.split("/")[0].upper())

    def _load_market_caps(self) -> dict[str, float]:
        path = self.cache_dir / f"coingecko_mcap_{utc_today().isoformat()}.json"
        if path.exists():
            log.info("读取本地 CoinGecko 市值缓存")
            return json.loads(path.read_text(encoding="utf-8"))
        caps: dict[str, float] = {}
        pages = self.cfg.data.coingecko_pages
        try:
            for page in range(1, pages + 1):
                log.info("获取 CoinGecko 市值，第 %d/%d 页", page, pages)
                data = self._get(f"{COINGECKO_API}/coins/markets", {
                    "vs_currency": "usd", "order": "market_cap_desc",
                    "per_page": COINGECKO_PER_PAGE, "page": page,
                })
                for c in data:
                    sym = str(c.get("symbol", "")).upper()
                    mc = c.get("market_cap")
                    if sym and mc and sym not in caps:  # 同名取市值更大的那个
                        caps[sym] = float(mc)
                time.sleep(2.5)  # CoinGecko 免费接口限速
        except Exception as e:  # noqa: BLE001 降级运行
            log.warning("CoinGecko 市值获取失败: %s", e)
            self.notes.append(f"市值数据获取失败（{e}），市值相关过滤与加分未生效")
        if caps:
            path.write_text(json.dumps(caps), encoding="utf-8")
        return caps

    # ---------------- futures listing ----------------
    def get_futures_listing_date(self, symbol: str) -> date | None:
        with self._meta_lock:
            if self._futures is None:
                self._futures = self._load_futures()
        return self._futures.get(self._raw(symbol))

    def _load_futures(self) -> dict[str, date]:
        log.info("读取 Binance 合约上线时间")
        try:
            info = self._get(f"{FUTURES_API}/fapi/v1/exchangeInfo")
        except Exception as e:  # noqa: BLE001
            log.warning("合约信息获取失败: %s", e)
            self.notes.append("Binance 合约上线日获取失败，未生成合约风险标记")
            return {}
        out = {}
        for s in info.get("symbols", []):
            if s.get("contractType") == "PERPETUAL" and s.get("onboardDate"):
                out[s["symbol"]] = datetime.fromtimestamp(s["onboardDate"] / 1000, tz=timezone.utc).date()
        return out
