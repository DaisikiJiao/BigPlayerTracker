"""吸筹检测命令行。"""
from __future__ import annotations

import json
import logging
import sys
from datetime import date
from pathlib import Path

import typer
from dotenv import load_dotenv

from .config import load_config
from .models import STAGE_CN, VERDICT_CN, Verdict

app = typer.Typer(add_completion=False, help="庄家吸筹形态扫描器")
log = logging.getLogger("accdet")


def _setup(ctx: typer.Context, config: Path | None, verbose: bool, log_file: Path | None = None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    handlers = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    old_level, old_propagate = log.level, log.propagate
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.propagate = False
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)

    @ctx.call_on_close
    def close_logging():
        for handler in handlers:
            log.removeHandler(handler)
            handler.close()
        log.setLevel(old_level)
        log.propagate = old_propagate

    try:
        load_dotenv()
        return load_config(config)
    except Exception as exc:
        log.error("读取配置失败：%s", exc)
        raise typer.Exit(1) from exc


def _parse_date(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


@app.command()
def scan(
    ctx: typer.Context,
    out: Path = typer.Option(Path("out"), help="输出目录（会在其下按日期建子目录）"),
    config: Path = typer.Option(None, help="配置文件，默认 config/default.yaml"),
    asof: str = typer.Option(None, help="评估日 YYYY-MM-DD，默认昨天（UTC 最后一根已收盘日线）"),
    symbols: str = typer.Option(None, help="只扫描这些交易对，逗号分隔，如 ABC/USDT,XYZ/USDT"),
    max_symbols: int = typer.Option(None, help="最多扫描多少个（按成交额排序）"),
    workers: int = typer.Option(None, help="并发线程数"),
    email: bool = typer.Option(True, "--email/--no-email", help="扫描完成后是否发邮件"),
    fresh: bool = typer.Option(False, help="忽略已有结果，重新扫描"),
    log_file: Path = typer.Option(None, help="同时将运行日志追加到指定文件"),
    verbose: bool = typer.Option(False, "-v", help="显示请求、缓存和图表等详细日志"),
):
    """全市场扫描，挑出吸筹形态的币种，并发送邮件通知。"""
    cfg = _setup(ctx, config, verbose, log_file)
    log.info("启动现货扫描")
    from .notify import send_scan_email
    from .pipeline import default_as_of
    from .providers.binance_provider import BinanceProvider
    from .scanner import scan_spot

    try:
        if max_symbols:
            cfg.universe.max_symbols = max_symbols
        as_of = _parse_date(asof) or default_as_of()
        provider = BinanceProvider(cfg)
        syms = [s.strip().upper() for s in symbols.split(",")] if symbols else None
        report = scan_spot(provider, cfg, out, as_of, syms, workers=workers, resume=not fresh)
    except Exception as exc:
        log.exception("现货扫描中止")
        raise typer.Exit(1) from exc
    results, errors, summary = report.results, report.errors, report.summary
    hits = sorted((d for d in results if d["verdict"] == Verdict.ACCUMULATING.value), key=lambda d: -d["score"])
    typer.echo(f"\n完成：扫描 {len(results)} 个，吸筹 {len(hits)} 个，失败 {len(errors)} 个")
    for d in hits:
        typer.echo(f"  ★ {d['symbol']:<14} 得分 {d['score']:5.1f}  等级 {d['level']:<9} 形态 {d['duration_days']} 天")
    watching = [d for d in results if d["verdict"] == Verdict.WATCHING.value]
    typer.echo(f"观察名单：{len(watching)} 个（详见报告）")
    typer.echo(f"报告：{report.markdown}\n汇总：{summary}")

    try:
        send_scan_email(report, cfg.email, email)
    except Exception as e:  # noqa: BLE001
        log.error("邮件发送失败：%s", e)
        raise typer.Exit(2)


@app.command()
def tui(
    out: Path = typer.Option(Path("out"), help="扫描输出和历史结果的根目录"),
    config: Path = typer.Option(None, help="配置文件，默认 config/default.yaml"),
    verbose: bool = typer.Option(False, "-v", help="在界面中显示详细日志"),
):
    """打开交互式终端界面。"""
    from .tui import TrackerApp

    try:
        load_dotenv()
        cfg = load_config(config)
    except Exception as exc:
        typer.echo(f"读取配置失败：{exc}", err=True)
        raise typer.Exit(1) from exc
    TrackerApp(cfg, out, verbose=verbose).run()


@app.command()
def check(
    ctx: typer.Context,
    symbol: str = typer.Argument(..., help="交易对，如 ABC/USDT"),
    asof: str = typer.Option(None, help="评估日 YYYY-MM-DD"),
    chart: bool = typer.Option(False, help="输出证据图"),
    out: Path = typer.Option(Path("out/check")),
    config: Path = typer.Option(None),
    csv_dir: Path = typer.Option(None, help="使用本地 CSV 数据目录（CsvProvider）而不是 Binance"),
    verbose: bool = typer.Option(False, "-v"),
):
    """单币检测，打印 JSON 结果。"""
    cfg = _setup(ctx, config, verbose)
    log.info("开始检测 %s，日线来源 %s", symbol.upper(), csv_dir if csv_dir else "Binance")
    from .charts import render_chart
    from .market_context import enrich_detection
    from .pipeline import default_as_of, detect
    from .report import safe_name

    if csv_dir:
        from .providers.csv_provider import CsvProvider
        provider = CsvProvider(csv_dir)
    else:
        from .providers.binance_provider import BinanceProvider
        provider = BinanceProvider(cfg)
    r = detect(symbol.upper(), provider, cfg, as_of=_parse_date(asof))
    detail = enrich_detection(r.to_dict(), cfg, r.as_of, live=csv_dir is None and r.as_of == default_as_of())
    typer.echo(json.dumps(detail, ensure_ascii=False, indent=2))
    typer.echo(f"\n结论：{VERDICT_CN[r.verdict]} · {STAGE_CN[r.stage]} · 得分 {r.score:.1f}")
    if chart:
        log.info("生成 %s 的证据图", r.symbol)
        p = render_chart(r, out / f"{safe_name(r.symbol)}_{r.as_of}.png")
        typer.echo(f"证据图：{p}")


@app.command()
def context(
    ctx: typer.Context,
    symbols: str = typer.Option(..., help="币种或交易对，逗号分隔，例如 USDT 或 ABC/USDT,XYZ/USDT"),
    asof: str = typer.Option(None, help="历史评估日 YYYY-MM-DD，读取本地归档"),
    config: Path = typer.Option(None, help="配置文件，默认 config/default.yaml"),
):
    """单独采集并查看交易所充提、链上持仓和借贷数据。"""
    from .market_context import MarketContext
    from .pipeline import default_as_of

    cfg = _setup(ctx, config, False)
    as_of = _parse_date(asof) or default_as_of()
    with MarketContext(cfg, live=asof is None and cfg.market_context.enabled) as markets:
        selected = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        result = {s: markets.assess(s, as_of, cfg.universe.quote) for s in selected}
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("test-email")
def test_email(ctx: typer.Context, config: Path = typer.Option(None)):
    """发送一封测试邮件，检查 SMTP 配置。"""
    _setup(ctx, config, False)
    from email.message import EmailMessage

    from .notify import SmtpSettings, send

    s = SmtpSettings.from_env()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = "[庄家吸筹扫描] 测试邮件", s.sender, ", ".join(s.to)
    msg.set_content("SMTP 配置正常。")
    log.info("正在通过 SMTP 发送测试邮件")
    send(msg, s)
    typer.echo(f"测试邮件已发送至 {', '.join(s.to)}")


@app.command()
def evaluate(
    ctx: typer.Context,
    scan_dir: Path = typer.Option(..., help="已完成扫描的目录，读取其中 summary.csv 作为固定币池"),
    csv_dir: Path = typer.Option(Path("cache/ohlcv"), help="本地日线 CSV 或 Binance 缓存目录"),
    start: str = typer.Option(..., help="首个历史截面 YYYY-MM-DD"),
    end: str = typer.Option(..., help="最后历史截面 YYYY-MM-DD（需要再有 horizon 天数据）"),
    horizon: int = typer.Option(14, min=1, help="未来涨跌观察天数"),
    step_days: int = typer.Option(14, min=1, help="截面间隔天数"),
    out: Path = typer.Option(Path("out/validation")),
    config: Path = typer.Option(None),
):
    """离线历史截面诊断：分层后的未来涨跌及相对币池表现，不执行交易。"""
    cfg = _setup(ctx, config, False)
    log.info("启动历史截面诊断，读取币池 %s", scan_dir / "summary.csv")

    import pandas as pd
    from .providers.csv_provider import CsvProvider
    from .validation import evaluate_history

    universe = pd.read_csv(scan_dir / "summary.csv")["symbol"].tolist()
    csv_path, report = evaluate_history(universe, CsvProvider(csv_dir), cfg, date.fromisoformat(start),
                                      date.fromisoformat(end), out, step_days, horizon)
    typer.echo(report.read_text(encoding="utf-8"))
    typer.echo(f"逐笔诊断：{csv_path}\n报告：{report}")


@app.command()
def futures(
    ctx: typer.Context,
    symbols: str = typer.Option(None, help="指定合约，如 BTCUSDT,ETHUSDT"),
    max_symbols: int = typer.Option(None, min=1, help="按合约名称排序后限制数量"),
    holders_dir: Path = typer.Option(None, help="可选链上持仓日快照目录"),
    out: Path = typer.Option(Path("out/futures")),
    verbose: bool = typer.Option(False, "-v", help="显示详细请求日志"),
    config: Path = typer.Option(None, help="配置文件，默认 config/default.yaml"),
):
    """扫描 Binance USDT 永续合约，按最近完整四小时收盘评估近一天建仓迹象。"""
    cfg = _setup(ctx, config, verbose)
    log.info("启动 USDT 永续合约扫描")

    from collections import Counter
    from .perpetuals import scan_perpetuals
    from .providers.binance_provider import BinanceProvider
    from .providers.csv_provider import CsvProvider

    provider = BinanceProvider(cfg)
    selected = [s.strip().replace("/", "").upper() for s in symbols.split(",")] if symbols else None
    if holders_dir and not holders_dir.is_dir():
        raise typer.BadParameter("链上持仓目录不存在")
    try:
        rows, path = scan_perpetuals(provider, out, selected, max_symbols,
                                     CsvProvider(holders_dir) if holders_dir else None)
    finally:
        provider.client.close()
    typer.echo(f"{len(rows)} 个合约  {dict(Counter(r['status'] for r in rows))}\n{path}")
    if rows and all(r["status"] in ("读取失败", "数据不足") for r in rows):
        raise typer.Exit(2)


if __name__ == "__main__":
    app()
