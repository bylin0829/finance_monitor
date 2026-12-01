"""在真實的 PostgreSQL 上檢查 migration。需要 TEST_DATABASE_URL。"""

from datetime import UTC, date, datetime

import pytest
from alembic import command
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db


def test_migration_matches_models(migrated_engine: Engine):
    """models.py 改了卻忘記產生 migration 時，這個測試會失敗。"""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from finance_monitor.db.models import Base

    with migrated_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def _seed_graph(conn) -> int:
    conn.execute(
        text(
            "INSERT INTO entities (id, type, name) VALUES "
            "('NVDA', 'company', 'NVIDIA'), ('TW2382', 'company', '廣達')"
        )
    )
    return conn.execute(
        text(
            "INSERT INTO relations (from_id, to_id, relation_type, direction, weight, "
            "source_note, verified_at, valid_from) VALUES "
            "('NVDA', 'TW2382', 'supplier', 1, 0.6, '法說會', :d, :d) RETURNING id"
        ),
        {"d": date(2026, 1, 1)},
    ).scalar_one()


def test_relations_only_allow_closing_valid_to(migrated_engine: Engine):
    with migrated_engine.connect() as conn:
        trans = conn.begin()
        relation_id = _seed_graph(conn)

        # 允許：舊邊填 valid_to
        conn.execute(
            text("UPDATE relations SET valid_to = :d WHERE id = :id"),
            {"d": date(2026, 6, 30), "id": relation_id},
        )

        # 不允許：改其他欄位
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(
                    text("UPDATE relations SET weight = 0.9 WHERE id = :id"), {"id": relation_id}
                )
        # 不允許：valid_to 填過後再改
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(
                    text("UPDATE relations SET valid_to = NULL WHERE id = :id"), {"id": relation_id}
                )
        # 不允許：刪除
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("DELETE FROM relations WHERE id = :id"), {"id": relation_id})
        trans.rollback()


def test_impacts_are_immutable(migrated_engine: Engine):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with migrated_engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text(
                "INSERT INTO assets (id, asset_type, code, name, timezone) "
                "VALUES ('tw:2382', 'tw_stock', '2382', '廣達', 'Asia/Taipei')"
            )
        )
        article_id = conn.execute(
            text(
                "INSERT INTO articles (source, url, title, first_seen_at) "
                "VALUES ('test', 'https://example.com/a', 't', :now) RETURNING id"
            ),
            {"now": now},
        ).scalar_one()
        event_id = conn.execute(
            text(
                "INSERT INTO events (event_type, summary_zh, surprise, surprise_source, novelty, "
                "credibility, first_article_id) VALUES "
                "('EARN', '測試', 1.5, 'llm', 1, 'A', :a) RETURNING id"
            ),
            {"a": article_id},
        ).scalar_one()
        impact_id = conn.execute(
            text(
                "INSERT INTO impacts (event_id, asset_id, score, direction, confidence, horizon, "
                "path_explain, model_version, graph_as_of) VALUES "
                "(:e, 'tw:2382', 0.45, 1, 'low', 1, '測試路徑', 'v0', :now) RETURNING id"
            ),
            {"e": event_id, "now": now},
        ).scalar_one()

        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("UPDATE impacts SET score = 0 WHERE id = :id"), {"id": impact_id})
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("DELETE FROM impacts WHERE id = :id"), {"id": impact_id})
        trans.rollback()


def test_downgrade_and_upgrade_round_trip(migrated_engine: Engine, alembic_config):
    command.downgrade(alembic_config, "base")
    with migrated_engine.connect() as conn:
        remaining = conn.execute(
            text(
                "SELECT count(*) FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        ).scalar_one()
    assert remaining == 0
    command.upgrade(alembic_config, "head")
