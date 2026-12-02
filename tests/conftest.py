from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from finance_monitor.db.session import make_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def test_db_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    """每次測試用暫存目錄裡的新 SQLite 檔，不會碰到正式資料庫。"""
    path = tmp_path_factory.mktemp("db") / "test.db"
    return f"sqlite:///{path.as_posix()}"


@pytest.fixture(scope="session")
def alembic_config(test_db_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", test_db_url)
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def migrated_engine(test_db_url: str, alembic_config: Config) -> Iterator[Engine]:
    """升級到最新 migration 的測試資料庫（整個測試階段共用）。"""
    command.upgrade(alembic_config, "head")
    engine = make_engine(test_db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def fresh_engine(tmp_path: Path) -> Iterator[Engine]:
    """每個測試各自一個全新、已升級的資料庫，適合要從空表開始的寫入測試。"""
    url = f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()
