"""SQLite 連線設定：寫入交易一開始就拿寫入鎖，只讀的交易不拿。"""

import sqlite3

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from finance_monitor.db.session import write_session

pytestmark = pytest.mark.db


def _other_writer_blocked(engine: Engine) -> bool:
    """另一條連線（不等鎖）能不能開始寫入交易。"""
    other = sqlite3.connect(engine.url.database, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc)
        return True
    finally:
        other.close()


def test_write_session_takes_the_write_lock_up_front(fresh_engine: Engine):
    # 先讀後寫時，若讀之後別人寫入，普通 BEGIN 升級會立刻失敗；IMMEDIATE 一開始就拿鎖
    with write_session(fresh_engine) as session, session.begin():
        session.execute(text("SELECT 1"))
        assert _other_writer_blocked(fresh_engine)
    assert not _other_writer_blocked(fresh_engine)


def test_read_session_does_not_block_writers(fresh_engine: Engine):
    with Session(fresh_engine) as session:
        session.execute(text("SELECT count(*) FROM assets"))
        assert not _other_writer_blocked(fresh_engine)
