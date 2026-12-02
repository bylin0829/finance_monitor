from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from finance_monitor.config import get_settings

# 排程與網站是不同程序，會同時存取同一個檔案：寫入時等鎖最多這麼久，而不是立刻報錯
BUSY_TIMEOUT_MS = 30_000


def make_engine(url: str) -> Engine:
    """建立 SQLite engine，並在每條連線套用必要設定。

    - foreign_keys：SQLite 預設不檢查外鍵，要每條連線打開。
    - journal_mode=WAL：讀不擋寫、寫不擋讀；同一時間仍只有一個寫入者。
    - busy_timeout：遇到其他程序正在寫入時等待，而不是直接 database is locked。
    - recursive_triggers：讓 INSERT OR REPLACE 刪除舊列時也會觸發只新增表的 DELETE 觸發器。
    - 交易由 SQLAlchemy 自己發 BEGIN：pysqlite 預設的交易處理會讓 SAVEPOINT
      與交易內的 DDL 失效（SQLAlchemy 文件的 pysqlite 建議做法）。
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        raise ValueError(f"只支援 SQLite，收到：{parsed.get_backend_name()}")
    if parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA recursive_triggers = ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn) -> None:
        conn.exec_driver_sql("BEGIN")

    return engine


@lru_cache
def get_engine() -> Engine:
    return make_engine(get_settings().database_url)


@contextmanager
def session_scope() -> Iterator[Session]:
    """一個交易一個 session：正常結束 commit，發生例外 rollback。

    SQLite 同一時間只有一個寫入者，寫入的交易要短；大量回補請分批 commit。
    """
    session = sessionmaker(bind=get_engine())()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
