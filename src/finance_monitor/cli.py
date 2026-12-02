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
    """確認資料庫開得起來，並顯示檔案位置、SQLite 版本與目前的 migration 版本。"""
    from finance_monitor.db import get_engine

    engine = get_engine()
    with engine.connect() as conn:
        sqlite_version = conn.execute(text("SELECT sqlite_version()")).scalar_one()
        journal_mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar_one()
        has_version_table = conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'")
        ).scalar()
        revision = (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            if has_version_table
            else None
        )
    typer.echo(f"資料庫檔案：{engine.url.database}")
    typer.echo(f"SQLite：{sqlite_version}（journal_mode={journal_mode}）")
    typer.echo(f"migration 版本：{revision or '尚未執行'}")


@app.command()
def scheduler() -> None:
    """啟動排程（前景執行）。"""
    from finance_monitor import scheduler as sched

    sched.run()
