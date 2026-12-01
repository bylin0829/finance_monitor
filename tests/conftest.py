from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from finance_monitor.config import get_settings

ROOT = Path(__file__).resolve().parents[1]


def _recreate_database(url: str) -> None:
    target = make_url(url)
    admin = create_engine(target.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{target.database}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{target.database}"'))
    admin.dispose()


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = get_settings().test_database_url
    if not url:
        pytest.skip("未設定 TEST_DATABASE_URL")
    if make_url(url).database == make_url(get_settings().database_url).database:
        pytest.fail("TEST_DATABASE_URL 不能和 DATABASE_URL 指向同一個資料庫")
    return url


@pytest.fixture(scope="session")
def alembic_config(test_db_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", test_db_url)
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def migrated_engine(test_db_url: str, alembic_config: Config) -> Iterator[Engine]:
    """清空測試資料庫並升級到最新 migration。"""
    _recreate_database(test_db_url)
    command.upgrade(alembic_config, "head")
    engine = create_engine(test_db_url)
    yield engine
    engine.dispose()
