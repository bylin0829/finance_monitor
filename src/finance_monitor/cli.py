import logging
from pathlib import Path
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
    """因子、30 家國際大廠與股票池的台股公司寫入 entities；股票池與市場指標兩份 CSV 寫入 assets。"""
    from sqlalchemy.orm import Session

    from finance_monitor.db import get_engine
    from finance_monitor.factors import FACTORS, sync_factors
    from finance_monitor.universe import (
        read_companies,
        read_market_assets,
        read_universe,
        sync_assets,
        sync_companies,
        sync_tw_companies,
    )

    tw_rows, market_rows, companies = read_universe(), read_market_assets(), read_companies()
    with Session(get_engine()) as session, session.begin():
        sync_factors(session)
        sync_companies(session, companies)
        tw_rows = sync_tw_companies(session, tw_rows)
        result = sync_assets(session, tw_rows + market_rows)
    typer.echo(
        f"因子 {len(FACTORS)} 個；國際大廠 {len(companies)} 家；"
        f"台股 {len(tw_rows)} 個標的、市場指標 {len(market_rows)} 個"
    )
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


@app.command("market-prices")
def market_prices(
    start: Annotated[str | None, typer.Option(help="起始日 YYYY-MM-DD，預設 2023-01-01")] = None,
    end: Annotated[str | None, typer.Option(help="結束日 YYYY-MM-DD，預設今天（台北）")] = None,
) -> None:
    """抓因子代理指標與隔夜指標（FRED、Yahoo、中證指數、央行、上海航運交易所）。"""
    from datetime import date

    from finance_monitor.clock import taipei_today
    from finance_monitor.db import get_engine
    from finance_monitor.ingest import market_prices as job
    from finance_monitor.ingest.tw_prices import DEFAULT_HISTORY_START

    summary = job.update_market_prices(
        date.fromisoformat(start) if start else DEFAULT_HISTORY_START,
        date.fromisoformat(end) if end else taipei_today(),
        engine=get_engine(),
    )
    for asset_id, n in summary.rows.items():
        typer.echo(f"{asset_id}: {n} 筆")
    for asset_id, error in summary.failed.items():
        typer.echo(f"{asset_id}: 失敗 {error}", err=True)
    if summary.failed:
        raise typer.Exit(1)


@app.command("import-prices")
def import_prices(
    asset_id: Annotated[str, typer.Argument(help="assets.id，例如 idx:SCFI")],
    path: Annotated[
        Path, typer.Argument(help="CSV，欄位 date、close（可加 open、high、low、volume）")
    ],
) -> None:
    """從 CSV 匯入某個標的的歷史行情，已有的日期會被覆蓋。"""
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.market_prices import import_prices_csv

    n = import_prices_csv(get_engine(), asset_id, path)
    typer.echo(f"{asset_id}: 匯入 {n} 筆")


@app.command()
def calendar() -> None:
    """同步經濟行事曆的官方發布排程（美國 CPI、非農、GDP、PCE、ISM 製造業、FOMC）。"""
    from finance_monitor.ingest.calendar import daily_update

    summary = daily_update()
    for code, n in summary.added.items():
        typer.echo(f"{code}: 新增 {n}、刪除 {summary.removed[code]}")
    for code, reason in summary.skipped.items():
        typer.echo(f"{code}: 略過（{reason}）", err=True)


@app.command()
def earnings() -> None:
    """同步 30 家國際大廠的財報日（歷史：SEC 8-K 2.02；未來：Nasdaq 財報日曆）。"""
    from finance_monitor.ingest.earnings import daily_update

    summary = daily_update()
    for code, n in summary.added.items():
        typer.echo(f"{code}: 新增 {n}、刪除 {summary.removed[code]}")
    for code, reason in summary.skipped.items():
        typer.echo(f"{code}: 略過（{reason}）", err=True)


@app.command("graph-sync")
def graph_sync() -> None:
    """主題與關係表（seeds/themes.csv、seeds/relations.csv）同步到知識圖譜。先跑 universe-sync。"""
    from sqlalchemy.orm import Session

    from finance_monitor.clock import taipei_today
    from finance_monitor.db import get_engine
    from finance_monitor.graph import (
        graph_inputs,
        read_relations,
        read_themes,
        sync_relations,
        sync_themes,
    )

    themes = read_themes()
    with Session(get_engine()) as session, session.begin():
        sync_themes(session, themes)
        companies, theme_ids, tw_names = graph_inputs(session)
        if not tw_names or not companies:
            raise typer.BadParameter("資料庫還沒有台股公司或國際大廠實體，先執行 universe-sync")
        edges = read_relations(companies=companies, themes=theme_ids, tw_names=tw_names)
        result = sync_relations(session, edges, taipei_today())
    typer.echo(f"主題 {len(themes)} 個；關係 {len(edges)} 條")
    typer.echo(
        f"新增 {len(result.added)}、修改 {len(result.changed)}（舊邊填 valid_to 後新增）、"
        f"移除 {len(result.closed)}（填 valid_to）"
    )


@app.command("index-weights")
def index_weights() -> None:
    """抓期交所的加權指數成分股權重（只有最新一天；異常報酬扣除個股本身時用）。"""
    from finance_monitor.ingest.index_weights import update_index_weights

    day, written = update_index_weights()
    typer.echo(f"{day}：新增 {written} 筆")


@app.command()
def exposures() -> None:
    """估計因子敏感度與「照抄隔夜」基準係數（每月一版，補齊所有還沒估過的月份；
    第一次會回推到 2024 年初）。"""
    from finance_monitor.baseline import update_baseline
    from finance_monitor.db import get_engine
    from finance_monitor.exposures import update_exposures

    engine = get_engine()
    summary = update_exposures(
        engine, progress=lambda end, n: typer.echo(f"因子 {end}: 顯著 {n} 筆")
    )
    typer.echo(f"因子敏感度：新增 {len(summary.versions)} 個版本、{summary.rows} 筆")
    for code, reason in summary.skipped_factors.items():
        typer.echo(f"{code}: 略過（{reason}）", err=True)
    base = update_baseline(engine, progress=lambda end, n: typer.echo(f"基準 {end}: {n} 筆"))
    typer.echo(
        f"照抄隔夜基準：新增 {len(base.versions)} 個版本，"
        f"異常報酬 {base.rows['baseline']} 筆、原始報酬 {base.rows['baseline_raw']} 筆"
    )
    for regressor_id, reason in base.skipped.items():
        typer.echo(f"{regressor_id}: 略過（{reason}）", err=True)


@app.command()
def news(
    only: Annotated[str | None, typer.Option(help="只跑 gdelt 或 rss")] = None,
) -> None:
    """擷取一次新聞：GDELT GKG 原始檔與官方 RSS，去重後寫入 articles。"""
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.gdelt import GdeltPoller
    from finance_monitor.ingest.rss import RssPoller

    if only not in (None, "gdelt", "rss"):
        raise typer.BadParameter("--only 只能是 gdelt 或 rss")
    engine = get_engine()
    failed = False
    if only in (None, "gdelt"):
        typer.echo(f"GDELT：新增 {GdeltPoller(engine).poll()} 則")
    if only in (None, "rss"):
        from finance_monitor.config import get_settings

        summary = RssPoller(engine, contact_email=get_settings().contact_email).poll()
        for feed_id, n in summary.added.items():
            typer.echo(f"{feed_id}: 新增 {n} 則")
        for feed_id, error in summary.failed.items():
            typer.echo(f"{feed_id}: 失敗 {error}", err=True)
        failed = bool(summary.failed)
    if failed:
        raise typer.Exit(1)


@app.command()
def scheduler() -> None:
    """啟動排程（前景執行）。"""
    from finance_monitor import scheduler as sched

    sched.run()
