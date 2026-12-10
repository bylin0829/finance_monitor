"""外資布局候選的 Email 警示（spec「外資籌碼觀察」v0.26）。

- 觀察清單、收件人與 SMTP 和新聞事件的警示共用（.env 的 ALERT_WATCHLIST、ALERT_EMAIL_TO、SMTP_*）。
- 觀察清單裡的個股在最近一個交易日被列為布局候選時寄信；同一檔個股 REPEAT_DAYS 個交易日內
  只通知一次（flow_alerts 表）。一輪的所有候選合成一封信；寄失敗不記錄，下一輪重寄。
- 最近一個交易日的資料超過 STALE_DAYS 天（排程停過）就不寄，以免把舊訊號當成新的。

自用工具：信裡不用推介用語，附非投資建議的說明（spec「法規注意事項」）。
"""

import logging
import smtplib
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.alerts import EmailSender, Sender, watchlist_ids
from finance_monitor.clock import taipei_today
from finance_monitor.config import Settings
from finance_monitor.db.models import FlowAlert
from finance_monitor.db.session import write_session
from finance_monitor.foreign_flows import (
    RULES,
    Rules,
    Signal,
    compute_features,
    recent_panel,
    signal_day,
    signal_of,
)

log = logging.getLogger(__name__)

REPEAT_DAYS = 20
STALE_DAYS = 5
DISCLAIMER = (
    "本信由自用研究工具自動產生，只呈現外資買賣超與持股的統計，不是投資建議。"
    "布局候選的門檻是事先訂的，是否有參考價值見 `finance-monitor foreign-eval` 的歷史驗證。"
)


def watchlist_codes(text: str) -> list[str]:
    """和新聞警示共用觀察清單：「2330, tw:2317」→ ["2330", "2317"]；其他資產略過。"""
    return [i.removeprefix("tw:") for i in watchlist_ids(text) if i.startswith("tw:")]


def pending_signals(
    session: Session, codes: list[str], *, rules: Rules = RULES, today: date | None = None
) -> tuple[date | None, list[Signal]]:
    """回傳（訊號日，還沒通知過的布局候選）。"""
    if not codes:
        return None, []
    panel = recent_panel(session, rules.window * 2 + 5)
    features = compute_features(panel, rules)
    day = signal_day(features)
    if day is None or ((today or taipei_today()) - day).days > STALE_DAYS:
        return day, []
    since = panel.dates[max(0, panel.dates.index(day) - REPEAT_DAYS + 1)]
    notified = set(
        session.scalars(
            select(FlowAlert.code).where(FlowAlert.code.in_(codes), FlowAlert.date >= since)
        )
    )
    signals = []
    for code in dict.fromkeys(codes):
        if code in notified:
            continue
        signal = signal_of(features, panel, day, code)
        if signal and signal.candidate:
            signals.append(signal)
    return day, signals


def render(day: date, signals: list[Signal], site_url: str) -> tuple[str, str]:
    names = "、".join(f"{s.name}（{s.code}）" for s in signals)
    subject = f"[finance-monitor] 外資布局候選 {day:%m/%d}：{names}"
    blocks = []
    for s in signals:
        lines = [f"{s.code} {s.name}（{s.market}）：{len(s.conditions)} 項條件中 {s.met} 項成立"]
        lines += [f"  {'✔' if c.met else '✘'} {c.label}：{c.detail}" for c in s.conditions]
        lines.append(f"  詳情：{site_url.rstrip('/')}/foreign/{s.code}")
        blocks.append("\n".join(lines))
    body = (
        f"資料日期 {day}（交易所當天收盤後公布）\n\n"
        + "\n\n".join(blocks)
        + f"\n\n—\n{DISCLAIMER}\n"
    )
    return subject, body


@dataclass
class FlowAlertSummary:
    day: date | None = None
    sent: int = 0
    pending: int = 0
    skipped: str | None = None
    preview: tuple[str, str] | None = None
    codes: list[str] = field(default_factory=list)


def run_flow_alerts(
    engine: Engine,
    settings: Settings,
    *,
    sender: Sender | None = None,
    today: date | None = None,
    dry_run: bool = False,
    rules: Rules = RULES,
) -> FlowAlertSummary:
    summary = FlowAlertSummary(codes=watchlist_codes(settings.alert_watchlist))
    if not summary.codes:
        summary.skipped = "沒有設定 ALERT_WATCHLIST"
        return summary
    with Session(engine) as session:
        summary.day, signals = pending_signals(session, summary.codes, rules=rules, today=today)
    summary.pending = len(signals)
    if not signals or summary.day is None:
        return summary
    subject, body = render(summary.day, signals, settings.site_url)
    if dry_run:
        summary.preview = (subject, body)
        return summary
    if sender is None:
        try:
            sender = EmailSender(settings)
        except ValueError as exc:
            summary.skipped = str(exc)
            log.warning("外資布局警示 %d 則沒寄出：%s", len(signals), exc)
            return summary
    try:
        sender.send(subject, body)
    except (OSError, smtplib.SMTPException) as exc:
        summary.skipped = f"寄信失敗：{exc}"
        log.error("外資布局警示 %d 則寄信失敗，下一輪重寄：%s", len(signals), exc)
        return summary
    with write_session(engine) as session, session.begin():
        session.add_all(
            FlowAlert(code=s.code, date=summary.day, recipient=sender.recipient) for s in signals
        )
    summary.sent = len(signals)
    log.info("外資布局警示：寄出 %d 則給 %s", summary.sent, sender.recipient)
    return summary


def poll(engine: Engine | None = None) -> FlowAlertSummary:
    from finance_monitor.config import get_settings

    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return run_flow_alerts(engine, get_settings())
