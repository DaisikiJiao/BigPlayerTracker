import asyncio
import csv
import json
from datetime import date

from textual.widgets import Button, Checkbox, DataTable, Input, RichLog, Select, Static, TabbedContent

from accdet.config import AppConfig
from accdet.providers.mock_provider import make_series
from accdet.tui import TrackerApp


def _write_summary(path, rows):
    path.parent.mkdir(parents=True)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def test_tui_browses_spot_and_futures_history(tmp_path):
    spot = tmp_path / "v2" / "2026-11-18" / "summary.csv"
    futures = tmp_path / "futures" / "2026-11-20_1200" / "summary.csv"
    _write_summary(spot, [
        {"symbol": "BTC/USDT", "score": 52, "level": "watch", "stage": "none"},
        {"symbol": "ETH/USDT", "score": 77, "level": "strong", "stage": "mid"},
    ])
    _write_summary(futures, [{"symbol": "ETHUSDT", "status": "增仓下跌", "oi_change_24h": 0.1}])

    async def exercise():
        app = TrackerApp(AppConfig(), tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("f3")
            history = app.query_one("#history", Select)
            table = app.query_one(DataTable)
            details = app.query_one("#detail-text", Static)
            assert history.value == str(futures)
            assert table.row_count == 1
            assert "+10.00%" in str(details.render())

            history.value = str(spot)
            await pilot.pause()
            assert table.row_count == 2
            assert str(table.get_row_at(0)[0]) == "ETH/USDT"
            table.focus()
            await pilot.press("down")
            assert "BTC/USDT" in str(app.query_one("#detail-symbol", Static).render())

            app.query_one("#filter", Select).value = "strong"
            await pilot.pause()
            assert table.row_count == 1
            search = app.query_one("#search", Input)
            search.value = "ethusdt"
            await pilot.pause()
            assert table.row_count == 1
            search.value = "BTC"
            await pilot.pause()
            assert table.row_count == 0

    asyncio.run(exercise())


def test_tui_runs_offline_check_and_shows_result(tmp_path):
    end = date(2026, 11, 18)
    data = tmp_path / "data"
    data.mkdir()
    make_series("accumulation", end).to_csv(data / "ACCUSDT.csv", index=False)
    out = tmp_path / "out"

    async def exercise():
        app = TrackerApp(AppConfig(), out)
        async with app.run_test(size=(80, 24)) as pilot:
            assert not app.query_one("#email", Checkbox).value
            app.query_one("#job", Select).value = "check"
            await pilot.pause()
            await pilot.press("f5")
            assert "请输入一个交易对" in str(app.query_one("#status", Static).render())

            app.query_one("#symbols", Input).value = "acc/usdt"
            app.query_one("#as-of", Input).value = end.isoformat()
            app.query_one("#csv-dir", Input).value = str(data)
            app.query_one("#chart", Checkbox).value = True
            await pilot.click("#start")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.query_one("#pages", TabbedContent).active == "results"
            assert app.query_one(DataTable).row_count == 1
            assert "ACC/USDT" in str(app.query_one("#detail-symbol", Static).render())
            assert (out / "check" / "ACC_USDT_2026-11-18.png").is_file()
            assert not app.query_one("#start", Button).disabled
            await pilot.press("f4")
            assert app.query_one("#task-log", RichLog).lines
            await pilot.press("ctrl+q")

    asyncio.run(exercise())


def test_tui_shows_archived_context_and_queries_the_selected_row(tmp_path, monkeypatch):
    end = date(2026, 11, 18)
    summary = tmp_path / end.isoformat() / "summary.csv"
    _write_summary(summary, [
        {"symbol": "BONK/USDT", "score": 77, "level": "strong"},
        {"symbol": "JTO/USDT", "score": 52, "level": "watch"},
    ])
    details = summary.parent / "symbols" / "BONK_USDT.json"
    details.parent.mkdir()
    details.write_text(json.dumps({
        "symbol": "BONK/USDT", "as_of": end.isoformat(),
        "market_context": {
            "chain": "solana", "token_address": "mint",
            "exchange_flow": {"status": "基线不足", "source": "Nansen", "date": end.isoformat(),
                              "inflow_24h_tokens": 0, "outflow_24h_tokens": 24, "net_outflow_24h_tokens": 24,
                              "inflow_7d_tokens": 504, "outflow_7d_tokens": 260, "net_outflow_7d_tokens": -244,
                              "exchange_balance_tokens": 1244, "balance_change_7d_pct": 24.4},
            "holder_concentration": {"top10_pct": 12.345},
            "margin_borrow": {"rate_pct": 36.5, "rate_unit": "APR %", "unusual": False},
        },
    }, ensure_ascii=False), encoding="utf-8")
    requests = []

    def query(symbol, as_of, cfg):
        requests.append((symbol, as_of))
        return {"exchange_flow_status": "无归档数据"}

    monkeypatch.setattr("accdet.tui.query_context", query)

    async def exercise():
        app = TrackerApp(AppConfig(), tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("f3")
            await pilot.click("#--content-tab-detail-flow")
            flow = app.query_one("#flow-text", Static)
            text = str(flow.render())
            assert "基线不足" in text and "Nansen" in text
            assert "充值  0.00" in text and "提现  24.00" in text
            assert "净流出  -244.00" in text and "期末余额（代币）  1,244.00" in text
            assert "7 日余额变化（%）  +24.40" in text
            await pilot.click("#--content-tab-detail-holders")
            holders = str(app.query_one("#holders-text", Static).render())
            assert "前十大占比（%）  12.35" in holders
            assert "借币利率（APR %）  36.500" in holders
            assert "借币异常  否" in holders

            filters = app.query_one("#filter", Select)
            filters.value = "with_exchange_flow"
            await pilot.pause()
            table = app.query_one(DataTable)
            assert table.row_count == 1
            assert str(table.get_row_at(0)[1]) == "有数据"
            filters.value = "all"
            await pilot.pause()
            table.focus()
            await pilot.press("down")
            await pilot.click("#--content-tab-detail-flow")
            assert "本次扫描未记录" in str(flow.render())
            assert requests == []
            await pilot.press("f6")
            assert not table.display
            await pilot.click("#query-context")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert requests == [("JTO/USDT", end)]
            assert "补查结果" in str(flow.render()) and "无归档数据" in str(flow.render())
            await pilot.click("#query-context")
            assert "本次扫描未记录" in str(flow.render())
            await pilot.press("f6")
            assert table.display
            assert "exchange_flow" not in summary.read_text(encoding="utf-8-sig")

    asyncio.run(exercise())
