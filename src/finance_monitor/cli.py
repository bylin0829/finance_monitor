import logging

import typer
from sqlalchemy import text

from finance_monitor.config import get_settings

app = typer.Typer(help="finance-monitor 指令", no_args_is_help=True)


@app.callback()
def _setup_logging() -> None:
    logging.basicConfig(
        level=get_settings().log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


@app.command("db-check")
def db_check() -> None:
    """確認資料庫連得上，並顯示 PostgreSQL 版本與目前的 migration 版本。"""
    from finance_monitor.db import get_engine

    with get_engine().connect() as conn:
        server_version = conn.execute(text("SHOW server_version")).scalar_one()
        has_version_table = conn.execute(
            text("SELECT to_regclass('alembic_version') IS NOT NULL")
        ).scalar_one()
        revision = (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            if has_version_table
            else None
        )
    typer.echo(f"PostgreSQL：{server_version}")
    typer.echo(f"migration 版本：{revision or '尚未執行'}")


@app.command()
def scheduler() -> None:
    """啟動排程（前景執行）。"""
    from finance_monitor import scheduler as sched

    sched.run()
