from logging.config import fileConfig

from alembic import context

from finance_monitor.config import get_settings
from finance_monitor.db.models import Base
from finance_monitor.db.session import make_engine

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    # 測試會用 set_main_option 指定測試資料庫；平常從 DATABASE_URL 讀
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = make_engine(_database_url())
    try:
        with engine.connect() as connection:
            # SQLite 的 ALTER TABLE 能力有限，batch 模式用「建新表、搬資料、換名」完成改表。
            # make_engine 讓 SQLite 支援交易內的 DDL，整個 migration 失敗時會完整回復。
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
                transactional_ddl=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
