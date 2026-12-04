"""警示：觀察清單、信心度高、新穎度 ≥ 0.8、24 小時內的即時事件才寄；只寄一次；寄失敗下一輪重寄。"""

from datetime import timedelta

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.alerts import DISCLAIMER, run_alerts, watchlist_ids
from finance_monitor.clock import utc_now
from finance_monitor.config import Settings
from finance_monitor.db.models import Alert, Article, Asset, Event, Impact

NOW = utc_now()


def test_watchlist_ids():
    assert watchlist_ids(" 2330, 2317，tw:2454,") == ["tw:2330", "tw:2317", "tw:2454"]
    assert watchlist_ids("") == []


class FakeSender:
    recipient = "me@example.com"

    def __init__(self, error: Exception | None = None):
        self.sent: list[tuple[str, str]] = []
        self.error = error

    def send(self, subject: str, body: str) -> None:
        if self.error:
            raise self.error
        self.sent.append((subject, body))


def _add(
    session: Session,
    n: int,
    asset_id: str,
    *,
    confidence: str = "high",
    novelty: float = 1.0,
    age: timedelta = timedelta(hours=1),
    mode: str = "live",
) -> int:
    article = Article(
        source="gdelt/x.com", url=f"https://x.com/{n}", title=f"news {n}",
        first_seen_at=NOW - age, ingest_mode=mode,
    )  # fmt: skip
    session.add(article)
    session.flush()
    event = Event(
        event_type="EARN", summary_zh=f"事件 {n}", surprise=1.0, surprise_source="llm",
        novelty=novelty, credibility="A", first_article_id=article.id,
    )  # fmt: skip
    session.add(event)
    session.flush()
    session.add(
        Impact(
            event_id=event.id, asset_id=asset_id, score=0.5, direction=1, confidence=confidence,
            horizon=1, path_explain="NVIDIA → 供應商 → 台積電", model_version="m-test",
            graph_as_of=NOW - age,
        )
    )  # fmt: skip
    return event.id


@pytest.fixture
def seeded(fresh_engine: Engine) -> dict[str, int]:
    with Session(fresh_engine) as session, session.begin():
        for code, name in (("2330", "台積電"), ("2317", "鴻海")):
            session.add(
                Asset(id=f"tw:{code}", asset_type="tw_stock", code=code, name=name,
                      market="TWSE", timezone="Asia/Taipei")
            )  # fmt: skip
        return {
            "alert": _add(session, 1, "tw:2330"),
            "low": _add(session, 2, "tw:2330", confidence="low"),
            "stale_news": _add(session, 3, "tw:2330", novelty=0.5),
            "unwatched": _add(session, 4, "tw:2317"),
            "old": _add(session, 5, "tw:2330", age=timedelta(days=2)),
            "backfill": _add(session, 6, "tw:2330", mode="backfill"),
        }


SETTINGS = Settings(_env_file=None, alert_watchlist="2330")


@pytest.mark.db
def test_alert_is_sent_once_for_matching_impacts(fresh_engine: Engine, seeded: dict[str, int]):
    sender = FakeSender()
    summary = run_alerts(fresh_engine, SETTINGS, sender=sender, now=NOW)
    assert (summary.pending, summary.sent) == (1, 1)
    ((subject, body),) = sender.sent
    assert "台積電▲" in subject
    assert "事件 1" in body and f"/events/{seeded['alert']}" in body and DISCLAIMER in body
    assert "快照" in body  # 還沒有隔夜快照
    for word in ("買進", "賣出", "目標價"):
        assert word not in subject + body
    with Session(fresh_engine) as session:
        alert = session.scalar(select(Alert))
        assert (alert.event_id, alert.recipient, alert.reflection) == (
            seeded["alert"],
            "me@example.com",
            None,
        )
    again = run_alerts(fresh_engine, SETTINGS, sender=sender, now=NOW)
    assert (again.pending, again.sent, len(sender.sent)) == (0, 0, 1)


@pytest.mark.db
def test_failed_send_is_retried(fresh_engine: Engine, seeded: dict[str, int]):
    summary = run_alerts(fresh_engine, SETTINGS, sender=FakeSender(OSError("refused")), now=NOW)
    assert summary.sent == 0 and "寄信失敗" in summary.skipped
    with Session(fresh_engine) as session:
        assert session.scalar(select(func.count()).select_from(Alert)) == 0
    assert run_alerts(fresh_engine, SETTINGS, sender=FakeSender(), now=NOW).sent == 1


@pytest.mark.db
def test_without_settings_nothing_is_sent(fresh_engine: Engine, seeded: dict[str, int]):
    assert run_alerts(fresh_engine, Settings(_env_file=None), now=NOW).skipped.startswith(
        "沒有設定 ALERT_WATCHLIST"
    )
    no_smtp = run_alerts(fresh_engine, SETTINGS, now=NOW)
    assert no_smtp.pending == 1 and "SMTP_HOST" in no_smtp.skipped
    preview = run_alerts(fresh_engine, SETTINGS, now=NOW, dry_run=True).preview
    assert preview is not None and "事件 1" in preview[1]
    with Session(fresh_engine) as session:
        assert session.scalar(select(func.count()).select_from(Alert)) == 0
