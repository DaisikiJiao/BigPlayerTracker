import json
from datetime import date

from typer.testing import CliRunner

from accdet.charts import render_chart
from accdet.cli import app
from accdet.config import AppConfig
from accdet.notify import SmtpSettings, build_message, watchlist
from accdet.pipeline import detect
from accdet.providers import binance_provider
from accdet.providers.csv_provider import CsvProvider
from accdet.providers.mock_provider import MockProvider, make_series
from accdet.report import write_markdown, write_summary
from accdet.scanner import scan, summary_rows

END = date(2026, 11, 18)
SYMS = {"ACC/USDT": "accumulation", "WASH/USDT": "washout", "DIST/USDT": "distribution", "UP/USDT": "uptrend"}


def test_scan_reports_and_email(tmp_path):
    cfg = AppConfig()
    p = MockProvider(SYMS, END, market_caps={"ACC/USDT": 5e7, "WASH/USDT": 5e7})
    results, charts, errors = scan(list(SYMS), p, cfg, tmp_path, END, workers=2)
    assert not errors and len(results) == 4
    assert set(charts) == {"ACC/USDT", "WASH/USDT"}
    assert all(c.exists() and c.stat().st_size > 0 for c in charts.values())

    summary = write_summary(summary_rows(results), tmp_path)
    md = write_markdown(results, tmp_path, "t")
    assert "WASH/USDT" in md.read_text(encoding="utf-8")
    assert "evidence_families" in summary.read_text(encoding="utf-8-sig").splitlines()[0]

    s = SmtpSettings("h", 465, "u", "p", "from@x.com", ["to@x.com"])
    msg = build_message(results, charts, END.isoformat(), cfg.email, s, [summary])
    assert "2 个吸筹币种" in msg["Subject"]
    raw = msg.as_string()
    assert "image/png" in raw and "summary.csv" in raw

    # 断点续跑：第二次直接读取已有结果
    results2, charts2, _ = scan(list(SYMS), p, cfg, tmp_path, END)
    assert sorted(d["symbol"] for d in results2) == sorted(SYMS)
    assert set(charts2) == set(charts)


def test_scan_cli_reports_progress_and_appends_log(tmp_path, monkeypatch):
    provider = MockProvider(SYMS, END)
    get_ohlcv = provider.get_ohlcv
    fail = True

    def read_ohlcv(symbol, *args):
        if fail and symbol == "DIST/USDT":
            raise RuntimeError("模拟日线读取失败")
        return get_ohlcv(symbol, *args)

    monkeypatch.setattr(provider, "get_ohlcv", read_ohlcv)
    monkeypatch.setattr(provider, "notes", [], raising=False)
    monkeypatch.setattr(binance_provider, "BinanceProvider", lambda cfg: provider)
    log_path = tmp_path / "logs" / "scan.log"
    args = ["scan", "--symbols", "UP/USDT,DIST/USDT", "--asof", END.isoformat(),
            "--out", str(tmp_path / "out"), "--log-file", str(log_path), "--no-email"]
    runner = CliRunner()

    first = runner.invoke(app, args + ["-v"])
    assert first.exit_code == 0, first.output
    assert "现货进度 1/2（50.0%）" in first.stderr
    assert "现货进度 2/2（100.0%）" in first.stderr
    assert "DIST/USDT 检测失败：模拟日线读取失败" in first.stderr
    assert "DEBUG 开始检测" in first.stderr
    assert "现货进度" not in first.stdout
    first_log = log_path.read_text(encoding="utf-8")
    assert first_log == first.stderr

    fail = False
    resumed = runner.invoke(app, args)
    assert resumed.exit_code == 0, resumed.output
    assert "复用 1 个已有结果，待检测 1 个" in resumed.stderr
    assert "现货进度 2/2（100.0%） DIST/USDT" in resumed.stderr
    assert "DEBUG" not in resumed.stderr
    assert log_path.read_text(encoding="utf-8") == first_log + resumed.stderr


def test_csv_provider_roundtrip(tmp_path):
    make_series("accumulation", END).to_csv(tmp_path / "ACCUSDT.csv", index=False)
    (tmp_path / "meta.json").write_text(json.dumps({"ACCUSDT": {"market_cap": 5e7}}))
    r = detect("ACC/USDT", CsvProvider(tmp_path), AppConfig(), as_of=END)
    assert r.verdict.value == "accumulating"
    assert render_chart(r, tmp_path / "c.png").exists()
    json.dumps(r.to_dict())  # 可序列化


def test_watch_list_is_visible_in_both_email_formats():
    p = MockProvider({"ACC/USDT": "accumulation"}, END)
    d = detect("ACC/USDT", p, AppConfig(), as_of=END).to_dict()
    d.update(verdict="watching", level="watch")
    unrelated = dict(d, symbol="NONE/USDT", verdict="none", score=99)
    assert watchlist([d, unrelated], 45) == [d]
    settings = SmtpSettings("h", 465, "u", "p", "from@x.com", ["to@x.com"])
    msg = build_message([d, unrelated], {}, END.isoformat(), AppConfig().email, settings)
    assert "ACC/USDT" in msg.get_body(preferencelist=("plain",)).get_content()
    assert "观察名单" in msg.get_body(preferencelist=("html",)).get_content()
