from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from finance_monitor.config import get_settings


@lru_cache
def get_engine() -> Engine:
    # 連線一律用 UTC，避免 timestamptz 依伺服器時區被轉成台北時間顯示
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        connect_args={"options": "-c timezone=UTC"},
    )


@contextmanager
def session_scope() -> Iterator[Session]:
    """一個交易一個 session：正常結束 commit，發生例外 rollback。"""
    session = sessionmaker(bind=get_engine())()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
