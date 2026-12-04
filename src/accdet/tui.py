"""扫描器的交互式终端界面。"""
from __future__ import annotations

import csv
import logging
import math
from datetime import date
from pathlib import Path
from typing import cast

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Checkbox, DataTable, Footer, Input, Label, RichLog, Select, Static, TabbedContent, TabPane

from .config import AppConfig
from .report import CHECK_CN, EVIDENCE_CN, LEVEL_CN, STAGE_CN_STR, VERDICT_CN_STR, explain
from .market_context import CONTEXT_LABELS
from .tui_data import FLOW_AMOUNT_FIELDS, JOB_LABELS, Job, JobKind, Results, query_context, read_summary, run_job

_LEVEL_COLORS = {"strong": "bold green", "candidate": "green", "watch": "yellow", "risk": "red"}
_FUTURES_COLUMNS = (("涨跌", "24h 涨跌", "price_change_24h"),
                    ("持仓量", "24h 持仓量变化", "oi_change_24h"),
                    ("买卖差", "主动买卖差占比", "taker_delta_ratio"),
                    ("费率", "24h 资金费率", "funding_sum_24h"))
_FLOW_FILTER = "with_exchange_flow"
log = logging.getLogger("accdet")


def _numeric(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _number(value, spec: str) -> str:
    number = _numeric(value)
    return format(number, spec) if number is not None else "—"


def _has_flow(row: dict) -> bool:
    return any(_numeric(row.get(field)) is not None for field in FLOW_AMOUNT_FIELDS)


def _line(detail: Text, label: str, value=None) -> None:
    if value is not None and value != "":
        if detail:
            detail.append("\n")
        detail.append(f"{label}  ", style="bold")
        detail.append(str(value))


def _heading(detail: Text, label: str) -> None:
    if detail:
        detail.append("\n\n")
    detail.append(label, style="bold cyan")


def _context_status(detail: Text, row: dict, source: str, fallback: str = "本次扫描未记录") -> None:
    status = row.get(f"{source}_status") or fallback
    day = row.get(f"{source}_date")
    provider = row.get(f"{source}_source")
    _line(detail, "数据", " · ".join(part for part in (status, f"{day} UTC" if day else None, provider) if part))


def _context_collection(detail: Text, row: dict, source: str) -> None:
    _line(detail, "采集时间", row.get(f"{source}_observed_at"))
    _line(detail, "采集错误", row.get(f"{source}_collection_error"))


def _flag(value) -> str:
    return {"true": "是", "false": "否"}.get(str(value).strip().lower(), "—")


def _field(label: str, widget: Input | Select, classes: str = "") -> Horizontal:
    return Horizontal(Label(label), widget, classes=f"field {classes}")


def _symbols(value: str, kind: JobKind) -> list[str]:
    symbols = [part.strip().upper() for part in value.replace("，", ",").split(",") if part.strip()]
    for symbol in symbols:
        assets = symbol.split("/")
        if len(assets) > 2 or any(not asset.isalnum() for asset in assets):
            raise ValueError(f"交易对格式无效（{symbol}）")
    if kind == "check" and len(symbols) != 1:
        raise ValueError("请输入一个交易对，例如 BTC/USDT")
    if kind == "futures":
        symbols = [symbol.replace("/", "") for symbol in symbols]
    return list(dict.fromkeys(symbols))


class _LogLine(Message):
    def __init__(self, level: int, text: str, status: str):
        super().__init__()
        self.level = level
        self.text = text
        self.status = status


class _TaskFinished(Message):
    def __init__(self, results: Results | None, status: str):
        super().__init__()
        self.results = results
        self.status = status


class _ContextFinished(Message):
    def __init__(self, results: Results, symbol: str, day: date, data: dict | None, status: str):
        super().__init__()
        self.results = results
        self.symbol = symbol
        self.day = day
        self.data = data
        self.status = status


class _LogHandler(logging.Handler):
    def __init__(self, app: TrackerApp):
        super().__init__()
        self.app = app
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)s  %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.app.post_message(_LogLine(record.levelno, self.format(record), record.getMessage()))


class TrackerApp(App[None]):
    TITLE = "BigPlayerTracker"
    BINDINGS = [
        Binding("f2", "show('tasks')", "任务", key_display="F2", priority=True),
        Binding("f3", "show('results')", "结果", key_display="F3", priority=True),
        Binding("f4", "show('logs')", "日志", key_display="F4", priority=True),
        Binding("f5", "run_task", "开始运行", key_display="F5", priority=True),
        Binding("f6", "toggle_details", "展开详情", key_display="F6", priority=True),
        Binding("ctrl+q", "quit", "退出", key_display="Ctrl+Q", priority=True),
    ]
    CSS = """
    Screen { background: $background; }
    #brand { height: 1; padding: 0 2; background: $primary-darken-3; color: $foreground; text-style: bold; }
    #status { height: 2; padding: 0 2; color: $text-muted; }
    #status.running { color: $accent; }
    #status.failed { color: $error; }
    #pages { height: 1fr; }
    ContentTabs { padding: 0 1; }
    TabPane { padding: 0 1; height: 1fr; }
    #form { height: 1fr; padding: 0 1; }
    .field { height: 3; max-width: 94; }
    .field Label { width: 16; height: 3; content-align: left middle; }
    .field Input, .field Select { width: 1fr; }
    #options { height: auto; }
    #options Checkbox { margin-right: 2; }
    #start { margin: 0 1; }
    #results-controls { height: 3; }
    #history { width: 2fr; }
    #search, #filter { width: 1fr; }
    #result-info { height: auto; min-height: 1; max-height: 3; color: $text-muted; padding: 0 1; }
    #results-body { height: 1fr; }
    #results-table { width: 5fr; height: 1fr; }
    #details { width: 4fr; min-width: 36; height: 1fr; border-left: solid $primary; padding: 0 1; background: $surface; }
    #detail-symbol { height: 1; color: $accent; text-style: bold; padding: 0 1; }
    #detail-pages { height: 1fr; }
    #detail-pages ContentTabs { padding: 0; }
    #detail-pages TabPane { padding: 0; }
    .detail-scroll { height: 1fr; padding: 0 1; }
    .detail-scroll Static { height: auto; }
    #query-context { margin-top: 1; }
    .compact #results-body { layout: vertical; }
    .compact #results-table { width: 1fr; height: 2fr; }
    .compact #details { width: 1fr; min-width: 0; height: 3fr; border-left: none; border-top: solid $primary; }
    #results-body.expanded #results-table { display: none; }
    #results-body.expanded #details { width: 1fr; height: 1fr; border: none; }
    #task-log { height: 1fr; padding: 0 1; background: $surface; }
    """

    def __init__(self, cfg: AppConfig, out: Path, *, verbose: bool = False):
        super().__init__()
        self.cfg = cfg
        self.out = out
        self.verbose = verbose
        self.busy = False
        self.results: Results | None = None
        self.visible_rows: dict[str, dict] = {}
        self.detail_row: dict | None = None
        self.detail_day: date | None = None
        self.context_busy = False
        self.context_lookups: dict[str, tuple[date, dict]] = {}
        self.log_handler = _LogHandler(self)
        self.previous_logging: tuple[int, bool] | None = None

    def compose(self) -> ComposeResult:
        yield Static("BigPlayerTracker", id="brand")
        yield Static("就绪", id="status", markup=False)
        with TabbedContent(id="pages"):
            with TabPane("任务", id="tasks"):
                with VerticalScroll(id="form"):
                    yield _field("任务类型", Select([(label, kind) for kind, label in JOB_LABELS.items()],
                                                  value="spot", allow_blank=False, id="job"))
                    yield _field("交易对", Input(placeholder="BTC/USDT, ETH/USDT · 留空扫描币池", id="symbols"))
                    yield _field("评估日（UTC）", Input(placeholder="YYYY-MM-DD · 默认最近完整日线", id="as-of"),
                                 "spot check")
                    yield _field("币池上限", Input(placeholder="留空使用默认数量", id="limit"), "spot futures")
                    yield _field("持仓快照目录", Input(placeholder="可选", id="holders-dir"), "futures")
                    yield _field("本地日线目录", Input(placeholder="可选 · 留空使用 Binance", id="csv-dir"), "check")
                    with Horizontal(id="options"):
                        yield Checkbox("重新扫描", id="fresh", classes="spot")
                        yield Checkbox("发送邮件", id="email", classes="spot", disabled=not self.cfg.email.enabled)
                        yield Checkbox("保存证据图", id="chart", classes="check")
                yield Button("开始运行", id="start", variant="primary")
            with TabPane("扫描结果", id="results"):
                with Horizontal(id="results-controls"):
                    yield Select([], prompt="历史扫描", id="history")
                    yield Input(placeholder="搜索交易对", id="search")
                    yield Select([("全部", "all")], value="all", allow_blank=False, id="filter")
                yield Static("暂无扫描结果", id="result-info", markup=False)
                with Horizontal(id="results-body"):
                    yield DataTable(id="results-table", cursor_type="row", zebra_stripes=True, fixed_columns=1)
                    with Vertical(id="details"):
                        yield Static("选择交易对查看详情", id="detail-symbol", markup=False)
                        with TabbedContent(id="detail-pages"):
                            with TabPane("概览", id="detail-overview"):
                                with VerticalScroll(id="overview-scroll", classes="detail-scroll"):
                                    yield Static(id="detail-text", markup=False)
                            with TabPane("交易所充提", id="detail-flow"):
                                with VerticalScroll(id="flow-scroll", classes="detail-scroll"):
                                    yield Static(id="flow-text", markup=False)
                                    yield Static(id="query-note", markup=False)
                                    yield Button("补查所选币种", id="query-context", disabled=True)
                            with TabPane("持仓与借币", id="detail-holders"):
                                with VerticalScroll(id="holders-scroll", classes="detail-scroll"):
                                    yield Static(id="holders-text", markup=False)
            with TabPane("运行日志", id="logs"):
                yield RichLog(id="task-log", max_lines=1500, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        self.previous_logging = (log.level, log.propagate)
        log.setLevel(logging.DEBUG if self.verbose else logging.INFO)
        log.propagate = False
        log.addHandler(self.log_handler)
        self._show_fields("spot")
        self._show_context()
        self._refresh_history(select_latest=True)

    def on_unmount(self) -> None:
        log.removeHandler(self.log_handler)
        self.log_handler.close()
        if self.previous_logging is not None:
            level, log.propagate = self.previous_logging
            log.setLevel(level)

    def on_resize(self, event: events.Resize) -> None:
        self.screen.set_class(event.size.width < 104, "compact")

    def action_show(self, page: str) -> None:
        self.query_one("#pages", TabbedContent).active = page
        target = {"tasks": "#job", "results": self._result_focus(), "logs": "#task-log"}[page]
        self.query_one(target).focus()

    def _result_focus(self) -> str:
        if not self.query_one("#results-body").has_class("expanded"):
            return "#results-table"
        active = self.query_one("#detail-pages", TabbedContent).active
        return {"detail-flow": "#flow-scroll", "detail-holders": "#holders-scroll"}.get(active, "#overview-scroll")

    def action_toggle_details(self) -> None:
        if self.query_one("#pages", TabbedContent).active == "results":
            self.query_one("#results-body").toggle_class("expanded")
            self.query_one(self._result_focus()).focus()

    async def action_quit(self) -> None:
        if self.busy or self.context_busy:
            self.notify("任务运行中，完成后可退出", severity="warning")
            return
        await super().action_quit()

    @on(Select.Changed, "#job")
    def _job_changed(self, event: Select.Changed) -> None:
        self._show_fields(cast(JobKind, event.value))

    def _show_fields(self, kind: JobKind) -> None:
        for widget in self.query(".spot, .futures, .check"):
            widget.display = widget.has_class(kind)
        self.query_one("#options").display = kind != "futures"
        self.query_one("#symbols", Input).placeholder = {
            "spot": "BTC/USDT, ETH/USDT · 留空扫描币池",
            "futures": "BTCUSDT, ETHUSDT · 留空扫描全部合约",
            "check": "BTC/USDT",
        }[kind]

    @on(Button.Pressed, "#start")
    def action_run_task(self) -> None:
        if self.busy or self.context_busy:
            return

        def value(selector: str) -> str:
            return self.query_one(selector, Input).value.strip()

        kind = cast(JobKind, self.query_one("#job", Select).value)
        try:
            symbols = _symbols(value("#symbols"), kind)
            day = value("#as-of") if kind != "futures" else ""
            try:
                as_of = date.fromisoformat(day) if day else None
                if as_of and as_of.isoformat() != day:
                    raise ValueError(day)
            except ValueError as exc:
                raise ValueError("评估日须为有效的 YYYY-MM-DD") from exc
            limit_text = value("#limit") if kind != "check" else ""
            if limit_text and (not limit_text.isascii() or not limit_text.isdecimal() or int(limit_text) < 1):
                raise ValueError("币池上限须为正整数")
            data_dir = {"spot": "", "futures": value("#holders-dir"), "check": value("#csv-dir")}[kind]
            if data_dir and not Path(data_dir).is_dir():
                raise ValueError(f"目录不存在（{data_dir}）")
        except (OSError, ValueError) as exc:
            self.action_show("tasks")
            self._set_status(str(exc), failed=True)
            return
        job = Job(kind, symbols, as_of, int(limit_text) if limit_text else None, Path(data_dir) if data_dir else None,
                  fresh=self.query_one("#fresh", Checkbox).value, email=self.query_one("#email", Checkbox).value,
                  chart=self.query_one("#chart", Checkbox).value)
        self.busy = True
        self.query_one("#start", Button).disabled = True
        self._show_context()
        self.query_one("#task-log", RichLog).clear()
        self._set_status(f"准备运行{JOB_LABELS[kind]}")
        self.action_show("logs")
        self._execute(job)

    @work(thread=True)
    def _execute(self, job: Job) -> None:
        try:
            results, status = run_job(job, self.cfg, self.out)
        except Exception as exc:
            log.exception("%s失败", JOB_LABELS[job.kind])
            self.post_message(_TaskFinished(None, f"{JOB_LABELS[job.kind]}失败 · {exc}"))
        else:
            self.post_message(_TaskFinished(results, status))

    def _set_status(self, text: str, *, failed: bool = False) -> None:
        status = self.query_one("#status", Static)
        status.update(text.replace("\n", " "))
        status.set_class(self.busy or self.context_busy, "running")
        status.set_class(failed, "failed")

    @on(_LogLine)
    def _show_log(self, event: _LogLine) -> None:
        color = "red" if event.level >= logging.ERROR else "yellow" if event.level >= logging.WARNING else ""
        self.query_one("#task-log", RichLog).write(Text(event.text, style=color))
        if self.busy and event.level >= logging.INFO:
            self._set_status(event.status)

    @on(_TaskFinished)
    def _task_finished(self, event: _TaskFinished) -> None:
        self.busy = False
        self.query_one("#start", Button).disabled = False
        self._set_status(event.status, failed=event.results is None)
        if event.results is not None:
            self._refresh_history(event.results.summary)
            self._show_results(event.results)
            if self.query_one("#pages", TabbedContent).active == "logs":
                self.action_show("results")
        else:
            self._show_context()

    def _refresh_history(self, selected: Path | None = None, *, select_latest: bool = False) -> None:
        paths = sorted(self.out.rglob("summary.csv"), key=lambda p: (p.parent.name, str(p)), reverse=True)
        menu = self.query_one("#history", Select)
        menu.set_options([(str(p.parent.relative_to(self.out)), str(p)) for p in paths])
        menu.disabled = not paths
        if paths and select_latest:
            selected = paths[0]
        if selected in paths:
            menu.value = str(selected)

    @on(Select.Changed, "#history")
    def _history_changed(self, event: Select.Changed) -> None:
        if not isinstance(event.value, str):
            return
        path = Path(event.value)
        if self.results is not None and self.results.summary == path:
            return
        try:
            results = read_summary(path)
        except (OSError, ValueError, csv.Error) as exc:
            self.notify(str(exc), title="读取历史结果失败", severity="error")
        else:
            self._show_results(results)

    def _show_results(self, results: Results) -> None:
        self.results = results
        self.context_lookups.clear()
        filters = self.query_one("#filter", Select)
        if results.kind == "futures":
            choices = [(status, status) for status in sorted({row["status"] for row in results.rows if row.get("status")})]
        else:
            results.rows.sort(key=lambda row: _numeric(row.get("score")) or 0, reverse=True)
            choices = [(label, key) for key, label in LEVEL_CN.items() if any(row.get("level") == key for row in results.rows)]
        if any(_has_flow(row) for row in results.rows):
            choices.append(("有充提数据", _FLOW_FILTER))
        filters.set_options([("全部", "all"), *choices])
        filters.value = "all"
        self.query_one("#search", Input).value = ""
        self._render_table()

    @on(Input.Changed, "#search")
    @on(Select.Changed, "#filter")
    def _render_table(self) -> None:
        if self.results is None:
            return
        table = self.query_one("#results-table", DataTable)
        table.clear(columns=True)
        futures = self.results.kind == "futures"
        if futures:
            table.add_columns("交易对", "充提", "状态", *[header for header, _, _ in _FUTURES_COLUMNS])
        else:
            table.add_columns("交易对", "充提", "等级", "得分", "阶段", "形态天数")
        search = self.query_one("#search", Input).value.strip().upper().replace("/", "")
        selected = self.query_one("#filter", Select).value
        key = "status" if futures else "level"
        self.visible_rows.clear()
        flow_count = 0
        for row in self.results.rows:
            has_flow = _has_flow(row)
            flow_count += has_flow
            symbol = row.get("symbol") or ""
            if not symbol or search not in symbol.upper().replace("/", ""):
                continue
            if selected == _FLOW_FILTER and not has_flow:
                continue
            if selected not in ("all", _FLOW_FILTER) and row.get(key) != selected:
                continue
            row_key = str(len(self.visible_rows))
            if futures:
                cells = [row.get("status") or "—", *[_number(row.get(field), "+.2%") for _, _, field in _FUTURES_COLUMNS]]
            else:
                level = row.get("level") or ""
                cells = [Text(LEVEL_CN.get(level, level or "—"), style=_LEVEL_COLORS.get(level, "")),
                         _number(row.get("score"), ".1f"), STAGE_CN_STR(row.get("stage") or "—"),
                         str(row.get("duration_days") or "—")]
            flow = Text("有数据", style="green") if has_flow else Text("—", style="dim")
            table.add_row(Text(symbol), flow, *(Text(cell) if isinstance(cell, str) else cell for cell in cells), key=row_key)
            self.visible_rows[row_key] = row
        source = f" · {self.results.summary}" if self.results.summary is not None else ""
        self.query_one("#result-info", Static).update(
            f"{JOB_LABELS[self.results.kind]} · 显示 {len(self.visible_rows)}/{len(self.results.rows)} 条 · 有充提数据 {flow_count} 条{source}"
        )
        if self.visible_rows:
            table.move_cursor(row=0)
            self._show_details(self.visible_rows["0"])
        else:
            self._show_details(None)

    @on(DataTable.RowHighlighted, "#results-table")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row != event.data_table.cursor_row:
            return
        row = self.visible_rows.get(event.row_key.value)
        if row is not None:
            self._show_details(row)

    def _show_details(self, row: dict | None) -> None:
        assert self.results is not None
        self.detail_row = row
        symbol = row["symbol"] if row else ""
        detection, chart = self.results.spot_details(symbol) if row and self.results.kind != "futures" else ({}, None)
        self.detail_day = self.results.evaluation_day(row, detection) if row else None
        self.query_one("#detail-symbol", Static).update(symbol or "暂无匹配结果")
        self.query_one("#detail-text", Static).update(self._overview(row, detection, chart) if row else "")
        self._show_context()
        for scroll in self.query(".detail-scroll").results(VerticalScroll):
            scroll.scroll_home(animate=False)

    def _overview(self, row: dict, detection: dict, chart: Path | None) -> Text:
        assert self.results is not None
        detail = Text()
        if self.results.kind == "futures":
            _line(detail, "状态", row.get("status"))
            _line(detail, "收盘（UTC）", row.get("cutoff_utc"))
            _line(detail, "原因", row.get("reason"))
            for _, label, field in _FUTURES_COLUMNS:
                _line(detail, label, _number(row.get(field), "+.2%"))
            if row.get("holder_change_pp") not in (None, ""):
                _line(detail, "本地持仓快照变化（百分点）", _number(row["holder_change_pp"], "+.2f"))
        else:
            _line(detail, "评估日（UTC）", self.detail_day)
            _line(detail, "结论", VERDICT_CN_STR(row.get("verdict") or ""))
            level = row.get("level") or ""
            stage = row.get("stage") or ""
            _line(detail, "评分", f"{_number(row.get('score'), '.1f')} · {LEVEL_CN.get(level, level or '—')}")
            _line(detail, "形态阶段", STAGE_CN_STR(stage))
            _line(detail, "形态天数", row.get("duration_days"))
            _line(detail, "收盘价", row.get("last_close"))
            for field, label, names in (("evidence_families", "证据家族", EVIDENCE_CN),
                                        ("failed_checks", "未通过检查", CHECK_CN)):
                keys = (row.get(field) or "").split("; ")
                _line(detail, label, "、".join(names.get(key, key) for key in keys if key))
            if detection.get("signals"):
                try:
                    _line(detail, "证据", explain(detection))
                except (AttributeError, KeyError, TypeError, ValueError):
                    pass  # 旧版或不完整的 JSON 仍可显示 CSV 汇总。
            _line(detail, "标记", row.get("flags"))
            notes = detection.get("data_notes")
            if isinstance(notes, list):
                _line(detail, "数据说明", "\n".join(map(str, notes)))
            _line(detail, "证据图", chart)
            _line(detail, "报告", self.results.markdown)
        if _flag(row.get("pre_breakout_watch")) == "是":
            _line(detail, "启动前观察", "平台期交易所异常净流出")
        return detail

    def _show_context(self) -> None:
        row = self.detail_row
        lookup = self.context_lookups.get(row["symbol"]) if row else None
        button = self.query_one("#query-context", Button)
        button.display = row is not None
        button.disabled = self.busy or self.context_busy or not self.cfg.market_context.enabled or self.detail_day is None
        button.label = "查看扫描快照" if lookup else "补查所选币种"
        note = ""
        if row and not lookup:
            if not self.cfg.market_context.enabled:
                note = "外部数据查询已关闭"
            elif self.detail_day is None:
                note = "缺少评估日，无法补查"
            elif not row.get("exchange_flow_status") and not _has_flow(row):
                note = "自动采集仅覆盖建仓候选。补查按评估日读取数据，实时请求可能消耗 Nansen 积分。"
            else:
                note = "补查按评估日读取数据，实时请求可能消耗 Nansen 积分。"
        self.query_one("#query-note", Static).update(note)
        origin = f"补查结果 · 评估日 {lookup[0]} UTC" if lookup else "扫描快照 · 净流出 = 提现 − 充值"
        data = lookup[1] if lookup else row
        flow = self._flow_details(data, origin, queried=lookup is not None) if data is not None else ""
        holder_origin = origin if lookup else "扫描快照"
        holders = self._holder_details(data, holder_origin) if data is not None else ""
        self.query_one("#flow-text", Static).update(flow)
        self.query_one("#holders-text", Static).update(holders)

    def _flow_details(self, row: dict, origin: str, *, queried: bool) -> Text:
        detail = Text(origin, style="dim")
        has_flow = _has_flow(row)
        fallback = "有数值" if has_flow else "补查无数据" if queried else "本次扫描未记录"
        _context_status(detail, row, "exchange_flow", fallback)
        if has_flow:
            for period, title in (("24h", "最近完整 UTC 日（24h）"), ("7d", "截至数据日的连续 7 日")):
                detail.append(f"\n{title} · 代币", style="bold cyan")
                for label, key, spec in (("充值", "inflow", ",.2f"), ("提现", "outflow", ",.2f"),
                                         ("净流出", "net_outflow", "+,.2f")):
                    _line(detail, label, _number(row.get(f"exchange_flow_{key}_{period}_tokens"), spec))
            _heading(detail, "交易所余额")
            _line(detail, "期末余额（代币）", _number(row.get("exchange_flow_exchange_balance_tokens"), ",.2f"))
            _line(detail, "7 日余额变化（%）", _number(row.get("exchange_flow_balance_change_7d_pct"), "+.2f"))
            _line(detail, "7 日净流出占期初余额（%）", _number(row.get("exchange_flow_net_pct_of_start_balance"), "+.2f"))
            _line(detail, "异常净流出", _flag(row.get("exchange_flow_unusual")))
            _line(detail, "滞后天数", _number(row.get("exchange_flow_lag_days"), ".0f"))
            _line(detail, "可用日数", _number(row.get("exchange_flow_observed_daily"), ".0f"))
        _context_collection(detail, row, "exchange_flow")
        if row.get("chain") or row.get("asset_mapping_status"):
            _heading(detail, "币种网络")
            for label, field in (("链", "chain"), ("地址", "token_address"), ("映射状态", "asset_mapping_status"),
                                 ("地址来源", "asset_mapping_source"), ("网络选择依据", "asset_mapping_method"),
                                 ("Binance 网络", "asset_mapping_networks")):
                _line(detail, label, row.get(field))
        return detail

    def _holder_details(self, row: dict, origin: str) -> Text:
        detail = Text(origin, style="dim")
        _heading(detail, CONTEXT_LABELS["holder_concentration"])
        _context_status(detail, row, "holder_concentration")
        _line(detail, "前十大占比（%）", _number(row.get("holder_concentration_top10_pct"), ".2f"))
        _line(detail, "30 日变化（百分点）", _number(row.get("holder_concentration_change_30d_pp"), "+.2f"))
        _line(detail, "集中度上升", _flag(row.get("holder_concentration_increased")))
        _context_collection(detail, row, "holder_concentration")
        _heading(detail, CONTEXT_LABELS["margin_borrow"])
        _context_status(detail, row, "margin_borrow")
        _line(detail, f"借币利率（{row.get('margin_borrow_rate_unit') or '%'}）",
              _number(row.get("margin_borrow_rate_pct"), ".3f"))
        _line(detail, "日利率（%）", _number(row.get("margin_borrow_daily_rate_pct"), ".4f"))
        _line(detail, "较基线变化（百分点）", _number(row.get("margin_borrow_change_pp"), "+.3f"))
        _line(detail, "借币异常", _flag(row.get("margin_borrow_unusual")))
        _context_collection(detail, row, "margin_borrow")
        return detail

    @on(Button.Pressed, "#query-context")
    def _request_context(self) -> None:
        if self.context_busy or self.busy or not self.cfg.market_context.enabled:
            return
        if self.results is None or self.detail_row is None or self.detail_day is None:
            return
        symbol = self.detail_row["symbol"]
        if self.context_lookups.pop(symbol, None) is not None:
            self._show_context()
            return
        self.context_busy = True
        self.query_one("#start", Button).disabled = True
        self._show_context()
        self._set_status(f"正在补查 {symbol} · {self.detail_day} UTC")
        self._load_context(self.results, symbol, self.detail_day)

    @work(thread=True)
    def _load_context(self, results: Results, symbol: str, day: date) -> None:
        try:
            data = query_context(symbol, day, self.cfg)
        except Exception as exc:
            log.exception("%s 外部数据补查失败", symbol)
            self.post_message(_ContextFinished(results, symbol, day, None, f"{symbol} 补查失败 · {exc}"))
        else:
            status = data.get("exchange_flow_status") or "无充提数据"
            self.post_message(_ContextFinished(results, symbol, day, data, f"{symbol} 补查完成 · {status}"))

    @on(_ContextFinished)
    def _context_finished(self, event: _ContextFinished) -> None:
        self.context_busy = False
        self.query_one("#start", Button).disabled = False
        self._set_status(event.status, failed=event.data is None)
        if event.data is not None and self.results is event.results:
            self.context_lookups[event.symbol] = (event.day, event.data)
        self._show_context()
        if self.detail_row and self.detail_row["symbol"] == event.symbol:
            self.query_one("#flow-scroll", VerticalScroll).scroll_home(animate=False)
