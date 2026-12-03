"""在真實的 SQLite 檔案上檢查 migration、觸發器與連線設定。"""

from datetime import UTC, date, datetime

import pytest
from alembic import command
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI
from finance_monitor.db.models import Article, Relation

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
        {"d": "2026-01-01"},
    ).scalar_one()


def test_relations_only_allow_closing_valid_to(migrated_engine: Engine):
    with migrated_engine.connect() as conn:
        trans = conn.begin()
        relation_id = _seed_graph(conn)

        # 允許：舊邊填 valid_to
        conn.execute(
            text("UPDATE relations SET valid_to = :d WHERE id = :id"),
            {"d": "2026-06-30", "id": relation_id},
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
            {"now": "2026-12-01 00:00:00.000000"},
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
            {"e": event_id, "now": "2026-12-01 00:00:00.000000"},
        ).scalar_one()

        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("UPDATE impacts SET score = 0 WHERE id = :id"), {"id": impact_id})
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("DELETE FROM impacts WHERE id = :id"), {"id": impact_id})
        trans.rollback()


def test_factor_exposures_are_immutable_and_check_model(migrated_engine: Engine):
    """0003 用 batch 模式重建了 factor_exposures，觸發器要跟著重建。"""
    insert = text(
        "INSERT INTO factor_exposures (asset_id, regressor_id, model, rho, beta, t_stat, n, "
        "lag_days, window_end) VALUES ('tw:2330', 'idx:SOX', :m, 0.1, 0.1, 2, 250, 1, "
        "'2026-10-30') RETURNING id"
    )
    with migrated_engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text(
                "INSERT INTO assets (id, asset_type, code, name, timezone) VALUES "
                "('tw:2330', 'tw_stock', '2330', '台積電', 'Asia/Taipei'), "
                "('idx:SOX', 'index', 'SOX', '費半', 'America/New_York')"
            )
        )
        row_id = conn.execute(insert, {"m": "baseline_raw"}).scalar_one()
        with pytest.raises(DBAPIError, match="CHECK"):
            with conn.begin_nested():
                conn.execute(insert, {"m": "unknown"})
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(
                    text("UPDATE factor_exposures SET rho = 0 WHERE id = :id"), {"id": row_id}
                )
        with pytest.raises(DBAPIError, match="append-only"):
            with conn.begin_nested():
                conn.execute(text("DELETE FROM factor_exposures WHERE id = :id"), {"id": row_id})
        trans.rollback()


def test_relations_trigger_locks_every_column(migrated_engine: Engine):
    """relations 加了欄位卻沒更新觸發器時，這個測試會失敗。"""
    columns = {c["name"] for c in inspect(migrated_engine).get_columns("relations")}
    with migrated_engine.connect() as conn:
        trigger_sql = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'relations_only_close_valid_to'")
        ).scalar_one()
    missing = [c for c in columns - {"valid_to"} if f"NEW.{c} IS NOT OLD.{c}" not in trigger_sql]
    assert missing == []


def test_timestamps_round_trip_as_utc(migrated_engine: Engine):
    taipei = datetime(2026, 12, 1, 21, 30, tzinfo=TAIPEI)
    with Session(migrated_engine) as session:
        session.add(
            Article(source="test", url="https://example.com/tz", title="t", first_seen_at=taipei)
        )
        session.flush()
        stored = session.execute(
            text("SELECT first_seen_at FROM articles WHERE url = 'https://example.com/tz'")
        ).scalar_one()
        assert stored == "2026-12-01 13:30:00.000000"

        article = session.query(Article).filter_by(url="https://example.com/tz").one()
        session.expire(article)
        assert article.first_seen_at == taipei
        assert article.first_seen_at.tzinfo is UTC

        # 預設值（created_at 等）與應用層寫入的格式一致，字串比較才等於時間比較
        default_now = session.execute(
            text("SELECT strftime('%Y-%m-%d %H:%M:%f000', 'now')")
        ).scalar_one()
        assert len(default_now) == len(stored)
        session.rollback()


def test_naive_datetime_is_rejected(migrated_engine: Engine):
    with Session(migrated_engine) as session:
        session.add(
            Article(
                source="test",
                url="https://example.com/naive",
                title="t",
                first_seen_at=datetime(2026, 12, 1, 13, 30),  # noqa: DTZ001
            )
        )
        with pytest.raises(Exception, match="必須帶時區"):
            session.flush()
        session.rollback()


def test_foreign_keys_are_enforced(migrated_engine: Engine):
    with Session(migrated_engine) as session:
        session.add(
            Relation(
                from_id="NOPE",
                to_id="NOPE",
                relation_type="supplier",
                direction=1,
                weight=1,
                source_note="x",
                verified_at=date(2026, 1, 1),
                valid_from=date(2026, 1, 1),
            )
        )
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            session.flush()
        session.rollback()


def test_connection_pragmas(migrated_engine: Engine):
    with migrated_engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() > 0


def test_downgrade_and_upgrade_round_trip(migrated_engine: Engine, alembic_config):
    command.downgrade(alembic_config, "base")
    with migrated_engine.connect() as conn:
        remaining = conn.execute(
            text(
                "SELECT count(*) FROM sqlite_master "
                "WHERE type IN ('table', 'trigger') "
                "AND name NOT IN ('alembic_version') AND name NOT LIKE 'sqlite_%'"
            )
        ).scalar_one()
    assert remaining == 0
    command.upgrade(alembic_config, "head")
