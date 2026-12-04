"""警示（spec「畫面規劃」5）：觀察清單裡的個股出現信心度「高」、新穎度 ≥ 0.8 的事件時寄 Email，
內容附已反映程度。

- 觀察清單、收件人與 SMTP 在 .env（ALERT_WATCHLIST、ALERT_EMAIL_TO、SMTP_*）；沒設定時不寄。
- 只看即時事件，而且是 LOOKBACK 內出現的（第一次設定觀察清單時，不會把舊事件一次寄出）。
- 同一事件、同一標的只通知一次（alerts 表），換 model_version 也不重寄。一輪的所有警示合成
  一封信；寄失敗不記錄，下一輪重寄。
- 已反映程度是寄信當下算的：晚上出現的事件，隔夜快照（08:45）還沒出來，信裡標「快照還沒出來」。
- 信心度要等回測算出各組命中率才會有「高」（impacts.py 目前一律寫「低」），在那之前不會寄出警示。

自用工具：信裡不用「買進」「賣出」「目標價」等推介用語，附非投資建議的說明（spec「法規注意事項」）。
"""

import logging
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Protocol

from sqlalchemy import Engine, exists, select
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI, to_utc, utc_now
from finance_monitor.config import Settings
from finance_monitor.db.models import Alert, Article, Asset, Event, Impact
from finance_monitor.db.session import write_session
from finance_monitor.reflection import Reflection, reflections

log = logging.getLogger(__name__)

CONFIDENCE = "high"
NOVELTY_MIN = 0.8
LOOKBACK = timedelta(hours=24)
CHANNEL = "email"
REFLECTION_NAMES = {"mostly": "多半已反映", "partial": "部分反映", "not_yet": "尚未反映"}
DISCLAIMER = "本信由自用研究工具自動產生，只呈現事件、關聯與歷史統計，不是投資建議。"


def watchlist_ids(text: str) -> list[str]:
    """「2330, 2317」→ ["tw:2330", "tw:2317"]；已經是 asset_id（含冒號）的照用。"""
    ids = []
    for item in text.replace("，", ",").split(","):
        item = item.strip()
        if item:
            ids.append(item if ":" in item else f"tw:{item}")
    return ids


@dataclass
class Candidate:
    impact: Impact
    event: Event
    asset: Asset
    first_seen_at: datetime
    reflection: Reflection | None = None


def pending_alerts(session: Session, asset_ids: list[str], now: datetime) -> list[Candidate]:
    """還沒通知過的警示，依事件時間先後。同一事件、同一標的有多個版本時取最新的判斷。"""
    if not asset_ids:
        return []
    rows = session.execute(
        select(Impact, Event, Asset, Article.first_seen_at)
        .join(Event, Event.id == Impact.event_id)
        .join(Article, Article.id == Event.first_article_id)
        .join(Asset, Asset.id == Impact.asset_id)
        .where(
            Impact.asset_id.in_(asset_ids),
            Impact.confidence == CONFIDENCE,
            Event.novelty >= NOVELTY_MIN,
            Article.ingest_mode == "live",
            Article.first_seen_at >= to_utc(now) - LOOKBACK,
            ~exists().where(Alert.event_id == Impact.event_id, Alert.asset_id == Impact.asset_id),
        )
        .order_by(Article.first_seen_at, Impact.id)
    ).all()
    latest: dict[tuple[int, str], Candidate] = {}
    for impact, event, asset, seen in rows:
        latest[(event.id, asset.id)] = Candidate(impact, event, asset, seen)
    return list(latest.values())


def attach_reflections(session: Session, candidates: list[Candidate]) -> None:
    from finance_monitor.backtest import load_market

    if not candidates:
        return
    try:
        market = load_market(session, {c.asset.id for c in candidates})
    except RuntimeError as exc:  # 還沒有台股行情
        log.warning("警示：算不出已反映程度：%s", exc)
        return
    by_event: dict[int, tuple[datetime, list[tuple[str, int]]]] = {}
    for c in candidates:
        by_event.setdefault(c.event.id, (c.first_seen_at, []))[1].append(
            (c.asset.id, c.impact.direction)
        )
    result = reflections(
        session, market, [(event_id, seen, js) for event_id, (seen, js) in by_event.items()]
    )
    for c in candidates:
        c.reflection = result.get((c.event.id, c.asset.id))


def _reflection_text(r: Reflection | None) -> str:
    if r is None:
        return "還沒有反應日開盤前的隔夜快照（每個交易日 08:45）"
    return (
        f"{REFLECTION_NAMES[r.level]}（隔夜隱含異常報酬 {r.implied:+.2%}，"
        f"這檔個股日異常報酬的標準差 {r.sigma:.2%}）"
    )


def render(candidates: list[Candidate], site_url: str) -> tuple[str, str]:
    names = "、".join(
        dict.fromkeys(f"{c.asset.name}{'▲' if c.impact.direction > 0 else '▼'}" for c in candidates)
    )
    subject = f"[finance-monitor] {len(candidates)} 則警示：{names}"
    blocks = []
    for c in candidates:
        seen = to_utc(c.first_seen_at).astimezone(TAIPEI)
        direction = "上漲 ▲" if c.impact.direction > 0 else "下跌 ▼"
        blocks.append(
            "\n".join(
                [
                    f"{c.asset.code} {c.asset.name}：可能{direction}（信心度高，分數 "
                    f"{c.impact.score:+.2f}）",
                    f"事件（{c.event.event_type}，{seen:%m/%d %H:%M} 台北）：{c.event.summary_zh}",
                    f"理由：{c.impact.path_explain}",
                    f"已反映程度：{_reflection_text(c.reflection)}",
                    f"詳情：{site_url.rstrip('/')}/events/{c.event.id}",
                ]
            )
        )
    body = "\n\n".join(blocks) + f"\n\n—\n{DISCLAIMER}\n"
    return subject, body


class Sender(Protocol):
    recipient: str

    def send(self, subject: str, body: str) -> None: ...


class EmailSender:
    def __init__(self, settings: Settings) -> None:
        if not (settings.smtp_host and settings.alert_email_to):
            raise ValueError("沒有設定 SMTP_HOST 或 ALERT_EMAIL_TO")
        self.settings = settings
        self.recipient = settings.alert_email_to

    def send(self, subject: str, body: str) -> None:
        s = self.settings
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = s.alert_email_from or s.smtp_user or s.alert_email_to
        message["To"] = self.recipient
        message.set_content(body)
        smtp_class = smtplib.SMTP_SSL if s.smtp_ssl else smtplib.SMTP
        with smtp_class(s.smtp_host, s.smtp_port, timeout=30) as smtp:
            if not s.smtp_ssl:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password or "")
            smtp.send_message(message)


@dataclass
class AlertSummary:
    sent: int = 0
    pending: int = 0
    skipped: str | None = None  # 沒寄的原因
    preview: tuple[str, str] | None = None  # dry_run 時的信件內容
    asset_ids: list[str] = field(default_factory=list)


def run_alerts(
    engine: Engine,
    settings: Settings,
    *,
    sender: Sender | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> AlertSummary:
    now = now or utc_now()
    summary = AlertSummary(asset_ids=watchlist_ids(settings.alert_watchlist))
    if not summary.asset_ids:
        summary.skipped = "沒有設定 ALERT_WATCHLIST"
        return summary
    with Session(engine) as session:
        candidates = pending_alerts(session, summary.asset_ids, now)
        summary.pending = len(candidates)
        if not candidates:
            return summary
        attach_reflections(session, candidates)
    subject, body = render(candidates, settings.site_url)
    if dry_run:
        summary.preview = (subject, body)
        return summary
    if sender is None:
        try:
            sender = EmailSender(settings)
        except ValueError as exc:
            summary.skipped = str(exc)
            log.warning("警示 %d 則沒寄出：%s", len(candidates), exc)
            return summary
    try:
        sender.send(subject, body)
    except (OSError, smtplib.SMTPException) as exc:
        summary.skipped = f"寄信失敗：{exc}"
        log.error("警示 %d 則寄信失敗，下一輪重寄：%s", len(candidates), exc)
        return summary
    with write_session(engine) as session, session.begin():
        session.add_all(
            Alert(
                event_id=c.event.id,
                asset_id=c.asset.id,
                impact_id=c.impact.id,
                channel=CHANNEL,
                recipient=sender.recipient,
                reflection=c.reflection.level if c.reflection else None,
            )
            for c in candidates
        )
    summary.sent = len(candidates)
    log.info("警示：寄出 %d 則給 %s", summary.sent, sender.recipient)
    return summary


def send_test(settings: Settings) -> str:
    """寄一封測試信，確認 SMTP 設定；回傳收件人。"""
    sender = EmailSender(settings)
    sender.send("[finance-monitor] 測試信", f"SMTP 設定正確，警示會寄到這裡。\n\n—\n{DISCLAIMER}\n")
    return sender.recipient


def poll(engine: Engine | None = None) -> AlertSummary:
    from finance_monitor.config import get_settings

    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return run_alerts(engine, get_settings())
