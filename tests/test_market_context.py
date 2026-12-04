import hashlib
import hmac
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pandas as pd

from accdet import scanner
from accdet.config import AppConfig, ChainAssetCfg
from accdet.market_context import MarketContext, _holder_metrics, decision_cutoff, enrich_detection
from accdet.providers.market_context import exchange_flows, margin_rates, midnight, top_holders
from accdet.report import summary_row, write_markdown
from accdet.validation import _context_diagnostics


END = date(2026, 11, 23)
ASSET = ChainAssetCfg(chain="solana", address="ExampleMint")


def test_nansen_uses_complete_buckets_and_token_amounts():
    start = END - timedelta(days=8)

    def respond(request):
        body = json.loads(request.content)
        assert body["label"] == "exchange"
        assert body["date"]["to"] == midnight(END + timedelta(days=1)).isoformat()
        assert request.headers["apikey"] == "test-nansen"
        rows = []
        for day, complete in ((start, True), (END, False)):
            rows.append({"date": midnight(day).isoformat(),
                         "bucket_end": midnight(day + timedelta(days=1)).isoformat(), "is_complete": complete,
                         "total_inflows_amount": 9, "total_outflows_amount": -21, "token_amount": 200})
        return httpx.Response(200, json={"data": rows, "pagination": {"is_last_page": True}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert exchange_flows(client, "test-nansen", ASSET, start, END) == [
            {"date": start.isoformat(), "inflow_tokens": 9, "outflow_tokens": 21, "balance_tokens": 200}]


def test_binance_uses_signed_margin_history_and_separate_units():
    def respond(request):
        unsigned, signature = request.url.query.rsplit(b"&signature=", 1)
        assert signature == hmac.new(b"test-secret", unsigned, hashlib.sha256).hexdigest().encode()
        assert parse_qs(unsigned.decode())["asset"] == ["BONK"]
        assert request.method == "GET" and request.url.path.endswith("/margin/interestRateHistory")
        return httpx.Response(200, json=[
            {"asset": "BONK", "timestamp": midnight(END).timestamp() * 1000, "dailyInterestRate": ".001", "vipLevel": 0},
            {"asset": "BONK", "timestamp": midnight(END + timedelta(days=1)).timestamp() * 1000,
             "dailyInterestRate": ".5", "vipLevel": 0},
        ])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert margin_rates(client, "test-key", "test-secret", "BONK", 0, END) == [
            {"date": END.isoformat(), "rate_pct": 36.5, "daily_rate_pct": 0.1}]


def test_holder_concentration_excludes_labels_and_known_addresses():
    asset = ChainAssetCfg(chain="ethereum", address="0xToken", excluded_holders=["0xAb"])
    rows = [{"address": "0xab", "ownership_percentage": 0.20},
            {"address": "0xcd", "address_label": "Binance Exchange", "ownership_percentage": 0.10}]
    rows.extend({"address": f"0xa{index}", "ownership_percentage": 0.03125} for index in range(12))
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
            200, json={"data": rows, "pagination": {"is_last_page": True}}))) as client:
        assert top_holders(client, "test-key", asset) == 0.3125


def test_holder_report_converts_new_and_legacy_nansen_fractions_to_percent():
    rows = [{"date": (END - timedelta(days=30)).isoformat(), "top10_pct": 0.375},
            {"date": END.isoformat(), "top10_fraction": 0.5}]

    result = _holder_metrics(rows, END, min_increase=1)

    assert result["top10_pct"] == 50
    assert result["change_30d_pp"] == 12.5
    assert result["increased"] is True


def test_history_uses_only_snapshots_known_at_decision_time(tmp_path):
    cfg = AppConfig()
    cfg.data.cache_dir = str(tmp_path)
    cfg.market_context.assets["BONK"] = ASSET
    cfg.market_context.aliases["1000BONK"] = "BONK"
    market = MarketContext(cfg)
    key = hashlib.sha256(json.dumps([ASSET.chain, ASSET.address]).encode()).hexdigest()[:24]
    directory = market.root / "exchange_flow" / key
    directory.mkdir(parents=True)
    cutoff = decision_cutoff(END, cfg.market_context)
    rows = []
    for offset in range(38, -1, -1):
        day = END - timedelta(days=offset)
        hot = offset < 7
        rows.append({"date": day.isoformat(), "inflow_tokens": 10, "outflow_tokens": 50 if hot else 10,
                     "balance_tokens": 9_000 + 40 * offset if hot else 9_280})
    for stamp, future in ((cutoff - timedelta(minutes=1), False), (cutoff + timedelta(minutes=1), True)):
        points = [{**row, "outflow_tokens": 10} for row in rows] if future else rows
        (directory / f"{stamp:%Y%m%dT%H%M%S.%fZ}.json").write_text(
            json.dumps({"observed_at": stamp.isoformat(), "rows": points}), encoding="utf-8")

    context = market.assess("1000BONKUSDT", END, price_setup=True)
    assert context["asset"] == "BONK"
    assert context["pre_breakout_watch"] is True
    assert context["exchange_flow"]["net_outflow_7d_tokens"] == 280
    assert context["exchange_flow"]["balance_change_7d_pct"] < 0
    assert market.assess("BONK/USDT", END, price_setup=False)["pre_breakout_watch"] is False
    assert market.assess("BONK/USDT", END - timedelta(days=1))["pre_breakout_watch"] is None

    detection = {"symbol": "BONK/USDT", "verdict": "none", "stage": "none", "score": 0, "duration_days": None,
                 "market_context": context}
    assert summary_row(detection)["exchange_flow_net_outflow_7d_tokens"] == 280
    assert "平台期异常净流出" in write_markdown([detection], tmp_path, "测试").read_text(encoding="utf-8")


def test_live_margin_history_is_reused_within_the_same_day(tmp_path, monkeypatch):
    cfg = AppConfig()
    cfg.data.cache_dir = str(tmp_path)
    cfg.market_context.assets["BONK"] = ASSET
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    calls = []
    monkeypatch.delenv("NANSEN_API_KEY", raising=False)
    monkeypatch.setenv("BINANCE_MARGIN_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_MARGIN_API_SECRET", "test-secret")

    def respond(request):
        calls.append(request)
        assert request.url.host == "api.binance.com"
        assert request.headers["X-MBX-APIKEY"] == "test-key"
        return httpx.Response(200, json=[
            {"asset": "BONK", "timestamp": midnight(day - timedelta(days=offset)).timestamp() * 1000,
             "dailyInterestRate": ".001" if offset == 0 else ".0001", "vipLevel": 0}
            for offset in range(15)
        ])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with MarketContext(cfg, live=True, client=client) as market:
            first = market.assess("BONK/USDT", day)
            assert first["exchange_flow"]["status"] == first["holder_concentration"]["status"] == "待配置密钥"
            margin = first["margin_borrow"]
            assert margin["rate_pct"] == 36.5 and margin["rate_unit"] == "APR %"
            assert margin["unusual"] is True
        with MarketContext(cfg, live=True, client=client) as market:
            assert market.assess("BONK/USDT", day) == first
    assert len(calls) == 1


def test_binance_mappings_are_selected_and_saved_for_future_scans(tmp_path, monkeypatch):
    cfg = AppConfig()
    cfg.data.cache_dir = str(tmp_path)
    cfg.data.requests_per_second = 0
    cfg.market_context.asset_mappings_dir = tmp_path / "config" / "asset_mappings"
    cfg.market_context.assets["BONK"] = ASSET
    for name, value in (("NANSEN_API_KEY", "test-nansen"), ("BINANCE_MARGIN_API_KEY", "test-key"),
                        ("BINANCE_MARGIN_API_SECRET", "test-secret")):
        monkeypatch.setenv(name, value)

    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    gmx = "0x" + "a" * 40
    ticker_networks = {
        "BONK": [("ETH", gmx)],
        "GMX": [("ARBITRUM", gmx), ("ARBITRUM", gmx.upper().replace("0X", "0x"))],
        "ANIME": [("ETH", gmx), ("ARBITRUM", gmx)],
        "FF": [("ETH", gmx), ("BSC", gmx)],
        "AMBIG": [("ETH", gmx), ("BSC", gmx)],
        "CONFLICT": [("ETH", gmx), ("ETH", "0x" + "b" * 40)],
        "MOVE": [("MOVE", ""), ("ETH", gmx)],
        "LUNC": [("LUNC", gmx)],
        "SOL": [("SOL", "")],
    }
    calls = []
    nansen_assets = []

    def respond(request):
        path = request.url.path
        calls.append(path)
        if path.endswith("/config/getall"):
            unsigned, signature = request.url.query.rsplit(b"&signature=", 1)
            assert signature == hmac.new(b"test-secret", unsigned, hashlib.sha256).hexdigest().encode()
            assert request.method == "GET" and request.headers["X-MBX-APIKEY"] == "test-key"
            return httpx.Response(200, json=[
                {"coin": symbol, "free": "private-wallet-value", "locked": "private-wallet-value",
                 "networkList": [{"network": network, "contractAddress": address,
                                  "isDefault": (symbol, network) == ("ANIME", "ARBITRUM"),
                                  "depositEnable": (symbol, network) == ("FF", "ETH"),
                                  "withdrawEnable": (symbol, network) == ("FF", "ETH")} for network, address in rows]}
                for symbol, rows in ticker_networks.items()
            ])
        if path.endswith("/interestRateHistory"):
            return httpx.Response(200, json=[])
        payload = json.loads(request.content)
        nansen_assets.append((payload["chain"], payload["token_address"]))
        if path.endswith("/flows"):
            data = [{"date": midnight(day).isoformat(), "bucket_end": midnight(day + timedelta(days=1)).isoformat(),
                     "is_complete": True, "total_inflows_amount": 1, "total_outflows_amount": -1, "token_amount": 500}]
        else:
            data = [{"address": f"address{i}", "ownership_percentage": 0.01} for i in range(10)]
        return httpx.Response(200, json={"data": data, "pagination": {"is_last_page": True}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with MarketContext(cfg, live=True, client=client) as market:
            assert market.assess("BONK/USDT", day)["asset_mapping"]["source"] == "配置文件"
            assert not any(path.endswith("/config/getall") for path in calls)
            resolved = market.assess("GMX/USDT", day)
            assert resolved["asset_mapping"]["source"] == "Binance 资产目录"
            assert (resolved["chain"], resolved["token_address"]) == ("arbitrum", gmx)
            anime = market.assess("ANIMEUSDT", day)
            assert anime["asset_mapping"]["method"] == "多链 · Binance 默认网络"
            assert anime["chain"] == "arbitrum"
            assert market.assess("MOVEUSDT", day)["asset_mapping"]["method"] == "多链 · 唯一可查询网络"
            assert market.assess("FFUSDT", day)["asset_mapping"]["method"] == "多链 · 唯一开放充提网络"
            for symbol, reason in (("AMBIG", "缺少明确优先项"), ("CONFLICT", "多个合约地址"), ("LUNC", "暂不支持"),
                                   ("SOL", "未提供代币地址"), ("BRETT", "无此币种")):
                result = market.assess(f"{symbol}USDT", day)
                assert reason in result["exchange_flow"]["status"]
                assert "chain" not in result
        with MarketContext(cfg, live=True, client=client) as market:
            assert market.assess("GMXUSDT", day)["asset_mapping"] == resolved["asset_mapping"]

    assert calls.count("/sapi/v1/capital/config/getall") == 1
    assert nansen_assets == [(ASSET.chain, ASSET.address)] * 2 + [("arbitrum", gmx)] * 2 + [("ethereum", gmx)] * 2
    assert "chain" not in MarketContext(cfg).assess("GMX/USDT", day - timedelta(days=1))
    snapshot, = tuple((market.root / "asset_catalog").rglob("*.json"))
    assert "private-wallet-value" not in snapshot.read_text(encoding="utf-8")
    mapping_dir = cfg.market_context.asset_mappings_dir
    assert {path.stem for path in mapping_dir.glob("*.json")} == {"asset-GMX", "asset-ANIME", "asset-MOVE", "asset-FF"}
    saved = json.loads((mapping_dir / "asset-ANIME.json").read_text(encoding="utf-8"))
    assert saved["method"] == "多链 · Binance 默认网络" and saved["network"] == "ARBITRUM"
    later = datetime.now(timezone.utc) + timedelta(days=3)
    asset, mapping = MarketContext(cfg)._asset_mapping("ANIME", later)
    assert asset == ChainAssetCfg(chain="arbitrum", address=gmx)
    assert mapping == anime["asset_mapping"]


def test_backtest_compares_only_covered_samples_in_the_same_day_and_level():
    rows = pd.DataFrame({
        "as_of": ["2026-11-10"] * 4, "level": ["candidate", "candidate", "candidate", "watch"],
        "pre_breakout_watch": [True, False, None, True],
        "holder_increase": [None] * 4, "margin_borrow_unusual": [None] * 4,
        "context_forward_return": [0.1, -0.1, 1.0, 0.5],
        "context_breakout_reached": [True, False, True, True],
    })
    report = "\n".join(_context_diagnostics(rows, AppConfig(), 2, 14))
    assert "| 平台叠加交易所异常净流出 | 2 / 1 | 1 | +20.00% | +100.00 个百分点 |" in report


def test_spot_scan_verifies_only_candidates_in_score_order(tmp_path, monkeypatch):
    def detection(symbol, verdict, level, score):
        return {"symbol": symbol, "verdict": verdict, "level": level, "score": score,
                "stage": "none", "duration_days": None, "flags": [], "signals": {}}

    watch = detection("BONK/USDT", "watching", "watch", 50)
    watch["market_context"] = {"margin_borrow": {"status": "已评估"}}
    candidates = [detection("JUP/USDT", "accumulating", "candidate", 65),
                  detection("LINK/USDT", "accumulating", "strong", 78)]
    calls = []

    def assess_context(self, symbol, as_of, quote, *, price_setup):
        calls.append(symbol)
        return {"margin_borrow": {"status": "已评估"}}

    monkeypatch.setattr(scanner, "scan", lambda *args, **kwargs: ([watch, *candidates], {}, []))
    monkeypatch.setattr(MarketContext, "assess", assess_context)
    symbols = [watch["symbol"], *(item["symbol"] for item in candidates)]
    report = scanner.scan_spot(SimpleNamespace(notes=[]), AppConfig(), tmp_path, END, symbols)

    assert calls == ["LINK/USDT", "JUP/USDT"]
    assert [row["symbol"] for row in report.results] == symbols
    assert "market_context" not in json.loads(
        (report.summary.parent / "symbols" / "BONK_USDT.json").read_text(encoding="utf-8"))
    assert pd.read_csv(report.summary)["margin_borrow_status"].notna().sum() == 2


def test_single_coin_check_verifies_only_candidates(monkeypatch):
    cfg = AppConfig()
    watch = {"symbol": "BONK/USDT", "verdict": "watching", "level": "watch"}
    candidate = {"symbol": "JUP/USDT", "verdict": "accumulating", "level": "candidate"}
    calls = []

    def assess_context(self, symbol, as_of, quote, *, price_setup):
        calls.append(symbol)
        return {"margin_borrow": {"status": "已评估"}}

    monkeypatch.setattr(MarketContext, "assess", assess_context)

    assert enrich_detection(watch, cfg, END, live=True) == watch
    result = enrich_detection(candidate, cfg, END, live=True)
    assert result["market_context"]["margin_borrow"]["status"] == "已评估"
    assert calls == ["JUP/USDT"]
