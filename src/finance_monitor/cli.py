import logging
from typing import Annotated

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
    # httpx 每個請求都記一行 INFO，回補時會洗版
    logging.getLogger("httpx").setLevel(logging.WARNING)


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


@app.command("universe-sync")
def universe_sync() -> None:
    """把 seeds/tw_universe.csv 的股票池與台股指數寫入 assets 表。"""
    from sqlalchemy.orm import Session

    from finance_monitor.db import get_engine
    from finance_monitor.universe import UNIVERSE_CSV, read_universe, sync_assets

    rows = read_universe()
    with Session(get_engine()) as session, session.begin():
        result = sync_assets(session, rows)
    typer.echo(f"{UNIVERSE_CSV.name}：{len(rows)} 個標的")
    typer.echo(f"新增 {len(result.added)}、更新 {len(result.updated)}")
    if result.not_in_csv:
        typer.echo(f"資料庫有、CSV 沒有（保留不刪）：{', '.join(result.not_in_csv)}")


@app.command("tw-prices")
def tw_prices(
    start: Annotated[
        str | None,
        typer.Option(
            help="起始日 YYYY-MM-DD。三個選項都不給時從最後一筆資料往回 10 天；"
            "只給 --end 或 --force 時從 2023-01-01"
        ),
    ] = None,
    end: Annotated[str | None, typer.Option(help="結束日 YYYY-MM-DD；預設今天（台北）")] = None,
    force: Annotated[bool, typer.Option(help="已經有資料的日期也重抓")] = False,
) -> None:
    """抓台股日線行情與除權息，並重算 adj_close。第一次回補：--start 2023-01-01。"""
    from datetime import date

    from finance_monitor.clock import taipei_today
    from finance_monitor.db import get_engine
    from finance_monitor.ingest import tw_prices as job

    engine = get_engine()
    if start is None and end is None and not force:
        summary = job.daily_update(engine)
    else:
        summary = job.update_tw_prices(
            date.fromisoformat(start) if start else job.DEFAULT_HISTORY_START,
            date.fromisoformat(end) if end else taipei_today(),
            engine=engine,
            force=force,
        )
    typer.echo(
        f"行情 {summary.price_rows} 筆、價格調整 {summary.adjustments} 筆、"
        f"adj_close 更新 {summary.adj_close_updated} 筆"
    )
    if summary.jumps:
        typer.echo(f"還原後單日漲跌超過 {job.MAX_DAILY_MOVE:.0%}，請確認是否漏了價格調整：")
        for jump in summary.jumps:
            typer.echo(f"  {jump}")


@app.command()
def scheduler() -> None:
    """啟動排程（前景執行）。"""
    from finance_monitor import scheduler as sched

    sched.run()
