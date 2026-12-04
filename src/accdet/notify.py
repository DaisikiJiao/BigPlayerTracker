"""SMTP 邮件通知。账号密码从环境变量 / .env 读取，不写进配置文件。

SMTP_HOST, SMTP_PORT(默认465), SMTP_USER, SMTP_PASSWORD, MAIL_FROM(默认=SMTP_USER), MAIL_TO(逗号分隔)
端口 465 用 SSL，其它端口用 STARTTLS。
"""
from __future__ import annotations

import html
import logging
import mimetypes
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from typing import TYPE_CHECKING

from .config import EmailCfg
from .models import Verdict
from .report import CHECK_CN, LEVEL_CN, STAGE_CN_STR, explain, fmt_usd

if TYPE_CHECKING:
    from .scanner import SpotReport

SSL_PORT = 465
log = logging.getLogger(__name__)


@dataclass
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str
    sender: str
    to: list[str]

    @classmethod
    def from_env(cls) -> "SmtpSettings":
        missing = [k for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO") if not os.getenv(k)]
        if missing:
            raise RuntimeError(f"邮件配置缺少环境变量：{', '.join(missing)}（参考 .env.example）")
        user = os.environ["SMTP_USER"]
        return cls(
            host=os.environ["SMTP_HOST"], port=int(os.getenv("SMTP_PORT", SSL_PORT)), user=user,
            password=os.environ["SMTP_PASSWORD"], sender=os.getenv("MAIL_FROM") or user,
            to=[x.strip() for x in os.environ["MAIL_TO"].split(",") if x.strip()],
        )


def watchlist(dicts: list[dict], min_score: float) -> list[dict]:
    return [d for d in dicts if d["verdict"] == Verdict.WATCHING.value and d["score"] >= min_score]


def send_scan_email(report: SpotReport, cfg: EmailCfg, enabled: bool) -> None:
    if not enabled or not cfg.enabled:
        log.info("邮件通知已关闭")
        return
    if not cfg.send_when_empty and not any(d["verdict"] == Verdict.ACCUMULATING.value for d in report.results):
        log.info("没有命中，按配置跳过邮件通知")
        return
    log.info("准备并发送扫描邮件")
    settings = SmtpSettings.from_env()
    msg = build_message(report.results, report.charts, report.as_of.isoformat(), cfg, settings,
                        [report.summary], report.notes)
    send(msg, settings)
    log.info("邮件已发送至 %s", ", ".join(settings.to))


def _row_html(d: dict, img_cid: str | None) -> str:
    flags = "<br>".join(html.escape(f) for f in d.get("flags", [])) or "-"
    img = f'<div><img src="cid:{img_cid[1:-1]}" style="max-width:720px;width:100%"></div>' if img_cid else ""
    return (f"<tr><td><b>{html.escape(d['symbol'])}</b></td><td>{d['score']:.1f}</td>"
            f"<td>{LEVEL_CN.get(d.get('level'), '-')}</td>"
            f"<td>{STAGE_CN_STR(d['stage'])}</td><td>{d['duration_days'] if d['duration_days'] is not None else '-'}</td>"
            f"<td>{fmt_usd(d.get('market_cap'))}</td><td>{html.escape(explain(d))}{img}</td><td>{flags}</td></tr>")


TABLE_HEAD = ("<table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:13px'>"
              "<tr style='background:#f3f3f3'><th>币种</th><th>得分</th><th>等级</th><th>阶段</th><th>形态天数</th>"
              "<th>市值</th><th>证据</th><th>标记</th></tr>")


def build_message(dicts: list[dict], charts: dict[str, Path], as_of: str, cfg: EmailCfg,
                  settings: SmtpSettings, attachments: list[Path] = (), notes: list[str] = ()) -> EmailMessage:
    hits = sorted((d for d in dicts if d["verdict"] == Verdict.ACCUMULATING.value), key=lambda x: -x["score"])
    watch = sorted(watchlist(dicts, cfg.watchlist_min_score), key=lambda x: -x["score"])
    msg = EmailMessage()
    msg["Subject"] = f"{cfg.subject_prefix} {as_of} 识别到 {len(hits)} 个吸筹币种" + (
        f"（{', '.join(d['symbol'].split('/')[0] for d in hits[:5])}{'…' if len(hits) > 5 else ''}）" if hits else "")
    msg["From"] = settings.sender
    msg["To"] = ", ".join(settings.to)

    text = [f"截至 {as_of}，扫描 {len(dicts)} 个币种，识别到吸筹 {len(hits)} 个。", ""]
    for d in hits[:cfg.max_items]:
        text.append(f"- {d['symbol']}  得分 {d['score']:.1f}  {STAGE_CN_STR(d['stage'])}  {explain(d)}")
    if watch:
        text += ["", "观察名单："]
        text.extend(f"- {d['symbol']}  得分 {d['score']:.1f}  {explain(d)}" for d in watch[:cfg.max_items])
    text += ["", "仅供研究，不构成投资建议。"]
    msg.set_content("\n".join(text))

    cids: dict[str, str] = {}
    for d in hits[:cfg.attach_charts_top]:
        if d["symbol"] in charts:
            cids[d["symbol"]] = make_msgid(domain="accdet.local")

    parts = [f"<h2>庄家吸筹扫描 · {html.escape(as_of)}</h2>",
             f"<p>扫描 <b>{len(dicts)}</b> 个币种，识别到吸筹 <b>{len(hits)}</b> 个"
             f"，观察名单 {len(watch)} 个。</p>"]
    if hits:
        parts += ["<h3>疑似吸筹（多维证据达标）</h3>", TABLE_HEAD]
        parts += [_row_html(d, cids.get(d["symbol"])) for d in hits[:cfg.max_items]]
        parts.append("</table>")
    if watch:
        parts += [f"<h3>观察名单（证据尚不足，得分 ≥ {cfg.watchlist_min_score:g}）</h3>", TABLE_HEAD]
        for d in watch[:cfg.max_items]:
            failed = [CHECK_CN.get(k, k) for k, ok in d.get("gates", {}).items() if not ok]
            dd = dict(d, flags=d.get("flags", []) + ([f"未通过：{', '.join(failed)}"] if failed else []))
            parts.append(_row_html(dd, None))
        parts.append("</table>")
    if notes:
        parts.append("<h4>数据说明</h4><ul>" + "".join(f"<li>{html.escape(n)}</li>" for n in notes) + "</ul>")
    parts.append("<p style='color:#888'>主动买卖差不代表资金净流入；评分不代表概率，形态天数不代表实际建仓时长。仅供研究。</p>")
    msg.add_alternative("".join(parts), subtype="html")

    html_part = msg.get_payload()[-1]
    for sym, cid in cids.items():
        html_part.add_related(charts[sym].read_bytes(), "image", "png", cid=cid,
                              filename=charts[sym].name)
    for p in attachments:
        if p and Path(p).exists():
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(Path(p).read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)
    return msg


def send(msg: EmailMessage, settings: SmtpSettings) -> None:
    ctx = ssl.create_default_context()
    if settings.port == SSL_PORT:
        with smtplib.SMTP_SSL(settings.host, settings.port, context=ctx, timeout=30) as s:
            s.login(settings.user, settings.password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.host, settings.port, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(settings.user, settings.password)
            s.send_message(msg)
