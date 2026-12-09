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
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # anthropic SDK 用的 HTTP 套件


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
    """因子、30 家國際大廠、國家與機構、股票池的台股公司（含英文名稱）寫入 entities；
    股票池、市場指標與隔夜快照（只在快照出現的標的）三份 CSV 寫入 assets。"""
    from finance_monitor.db import get_engine
    from finance_monitor.db.session import write_session
    from finance_monitor.factors import FACTORS, sync_factors
    from finance_monitor.universe import (
        read_agencies,
        read_companies,
        read_market_assets,
        read_other_companies,
        read_overnight_assets,
        read_tw_aliases,
        read_universe,
        sync_agencies,
        sync_assets,
        sync_companies,
        sync_tw_companies,
    )

    tw_rows, market_rows, companies = read_universe(), read_market_assets(), read_companies()
    agencies, tw_aliases = read_agencies(), read_tw_aliases()
    others = read_other_companies()
    known = {r["id"] for r in tw_rows} | {r["id"] for r in market_rows}
    overnight_rows = [
        {c: r[c] for c in ("id", "asset_type", "code", "name", "market", "timezone")}
        for r in read_overnight_assets(known=known)
        if r["new"]
    ]
    with write_session(get_engine()) as session, session.begin():
        sync_factors(session)
        sync_companies(session, companies)
        sync_agencies(session, agencies)
        sync_agencies(session, others)
        tw_rows = sync_tw_companies(session, tw_rows, tw_aliases)
        result = sync_assets(session, tw_rows + market_rows + overnight_rows)
    typer.echo(
        f"因子 {len(FACTORS)} 個；國際大廠 {len(companies)} 家（另 {len(others)} 家其他公司）；"
        f"國家與機構 {len(agencies)} 個；"
        f"台股 {len(tw_rows)} 個標的（{len(tw_aliases)} 家有英文名稱）、"
        f"市場指標 {len(market_rows)} 個、只在隔夜快照的標的 {len(overnight_rows)} 個"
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


@app.command()
def overnight() -> None:
    """立刻抓一次隔夜快照（排程每天台北 08:45 抓；清單在 seeds/overnight_assets.csv）。"""
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.overnight import take_snapshot

    summary = take_snapshot(get_engine())
    typer.echo(f"{summary.taken_at:%Y-%m-%d %H:%M} UTC：{summary.rows} 筆")
    for asset_id, error in summary.failed.items():
        typer.echo(f"{asset_id}: 失敗 {error}", err=True)
    if summary.failed:
        raise typer.Exit(1)


@app.command()
def scenarios() -> None:
    """重算未來 8 天排定事件的劇本（高於／低於預期時受影響的個股；排程每天台北 07:40 跑）。"""
    from finance_monitor.db import get_engine
    from finance_monitor.scenarios import update_scenarios

    summary = update_scenarios(get_engine())
    typer.echo(
        f"{summary.calendar_events} 個排程：{summary.written} 個情境有新版本、"
        f"{summary.unchanged} 個不變"
    )
    if summary.empty:
        typer.echo(f"沒有受影響個股：{'、'.join(summary.empty)}")


@app.command()
def alerts(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只顯示信件內容，不寄、不記錄")
    ] = False,
    test: Annotated[bool, typer.Option("--test", help="寄一封測試信，確認 SMTP 設定")] = False,
) -> None:
    """寄出還沒通知過的警示（觀察清單、信心度高、新穎度 ≥ 0.8；排程每 5 分鐘跑）。"""
    from finance_monitor.alerts import run_alerts, send_test
    from finance_monitor.config import get_settings
    from finance_monitor.db import get_engine

    settings = get_settings()
    if test:
        typer.echo(f"測試信已寄到 {send_test(settings)}")
        return
    summary = run_alerts(get_engine(), settings, dry_run=dry_run)
    if summary.skipped:
        typer.echo(f"沒有寄出：{summary.skipped}", err=True)
    if summary.preview:
        subject, body = summary.preview
        typer.echo(f"{subject}\n\n{body}")
    typer.echo(
        f"觀察 {len(summary.asset_ids)} 檔；待通知 {summary.pending} 則，寄出 {summary.sent} 則"
    )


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

    from finance_monitor.clock import taipei_today
    from finance_monitor.db import get_engine
    from finance_monitor.db.session import write_session
    from finance_monitor.graph import (
        graph_inputs,
        read_relations,
        read_themes,
        sync_relations,
        sync_themes,
    )

    themes = read_themes()
    with write_session(get_engine()) as session, session.begin():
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


@app.command("foreign-flows")
def foreign_flows(
    start: Annotated[
        str | None,
        typer.Option(help="起始日 YYYY-MM-DD；預設是還沒抓過時 6 個月前，抓過時最後一天往回 10 天"),
    ] = None,
    end: Annotated[str | None, typer.Option(help="結束日 YYYY-MM-DD（預設今天）")] = None,
    force: Annotated[bool, typer.Option("--force", help="已經抓過的日子也重抓")] = False,
) -> None:
    """全市場的日行情、三大法人買賣超與外資持股（證交所與櫃買中心；6 個月約 20 分鐘，
    中斷後重跑會接著抓；排程每個交易日台北 22:30 補最近 10 天）。"""
    from datetime import date

    from finance_monitor.db import get_engine
    from finance_monitor.ingest.chips import default_start, update_chips

    engine = get_engine()
    first = date.fromisoformat(start) if start else default_start(engine)
    last = date.fromisoformat(end) if end else None
    typer.echo(f"從 {first} 開始")
    summary = update_chips(
        engine,
        first,
        last,
        force=force,
        progress=lambda d, w: typer.echo(f"{d}: " + "、".join(f"{k} {n}" for k, n in w.items())),
    )
    typer.echo(f"交易日 {summary.days} 天、休市 {summary.holidays} 天；寫入 {summary.rows}")
    if summary.pending:
        typer.echo(
            "還沒公布（下次再抓）：" + "、".join(f"{k} {d}" for k, d in summary.pending), err=True
        )


@app.command("foreign-eval")
def foreign_eval() -> None:
    """外資布局訊號的歷史驗證：報告寫到 eval/foreign/。"""
    from finance_monitor.db import get_engine
    from finance_monitor.foreign_eval import run

    typer.echo(f"報告：{run(get_engine())}")


@app.command("foreign-alerts")
def foreign_alerts(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只顯示信件內容，不寄、不記錄")
    ] = False,
) -> None:
    """觀察清單裡的個股被列為外資布局候選時寄信（排程每個交易日抓完資料後跑）。"""
    from finance_monitor.config import get_settings
    from finance_monitor.db import get_engine
    from finance_monitor.flow_alerts import run_flow_alerts

    summary = run_flow_alerts(get_engine(), get_settings(), dry_run=dry_run)
    if summary.skipped:
        typer.echo(f"沒有寄出：{summary.skipped}", err=True)
    if summary.preview:
        subject, body = summary.preview
        typer.echo(f"{subject}\n\n{body}")
    typer.echo(
        f"觀察 {len(summary.codes)} 檔；資料日期 {summary.day or '—'}；"
        f"待通知 {summary.pending} 檔，寄出 {summary.sent} 檔"
    )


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


def _extractor(model: str | None, effort: str | None):
    """依設定建立 Extractor；沒有金鑰或模型時結束並說明。"""
    import anthropic
    from sqlalchemy.orm import Session

    from finance_monitor.candidates import EntityDictionary
    from finance_monitor.db import get_engine
    from finance_monitor.extraction import Extractor

    settings = get_settings()
    model = model or settings.extract_model
    if not settings.anthropic_api_key:
        typer.echo("沒有設定 ANTHROPIC_API_KEY（.env）", err=True)
        raise typer.Exit(1)
    if not model:
        typer.echo("請用 --model 指定模型，或在 .env 設定 EXTRACT_MODEL", err=True)
        raise typer.Exit(1)
    with Session(get_engine()) as session:
        entities = EntityDictionary.from_db(session)
    if not entities.ids("theme"):
        typer.echo("entities 沒有主題：先執行 universe-sync 與 graph-sync", err=True)
        raise typer.Exit(1)
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    return Extractor(client, model, entities, effort=effort or settings.extract_effort)


@app.command("extract-eval")
def extract_eval(
    model: Annotated[
        str, typer.Option(help="例：claude-opus-5-5、claude-sonnet-5-5、claude-haiku-5-5")
    ],
    effort: Annotated[
        str | None, typer.Option(help="low／medium／high；預設用 EXTRACT_EFFORT")
    ] = None,
    title_only: Annotated[bool, typer.Option("--title-only", help="只給標題，不給摘要")] = False,
    limit: Annotated[int | None, typer.Option(help="只跑前幾題（試跑用，不寫入 history）")] = None,
    workers: Annotated[int, typer.Option(help="同時呼叫 API 的數量")] = 4,
) -> None:
    """用 eval/extraction_testset.csv 的標註新聞評估事件抽取的準確率（spec 里程碑 3）。"""
    from finance_monitor.extraction_eval import (
        check_ids,
        load_testset,
        previous_best,
        report,
        run_eval,
        save,
        testset_hash,
    )

    extractor = _extractor(model, effort)
    items = load_testset()
    problems = check_ids(items, set(extractor.entities.entities))
    if problems:
        typer.echo("標註用到字典沒有的 id：" + "、".join(problems), err=True)
        raise typer.Exit(1)
    run = run_eval(
        extractor,
        items[:limit] if limit else items,
        title_only=title_only,
        workers=workers,
        testset=testset_hash(),
    )
    typer.echo(report(run))
    if limit:
        typer.echo("\n（--limit 試跑，不寫入 history）")
        return
    path, row = save(run)
    typer.echo(f"\n逐則結果：{path}")
    best = previous_best(run.model, run.mode, run.testset, exclude_file=row["results_file"])
    if best:
        diff = float(row["strict"]) - float(best["strict"])
        typer.echo(
            f"同一模型與模式的歷史最佳：{float(best['strict']):.1%}"
            f"（提示 {best['prompt_version']}）；"
            f"這次差 {diff:+.1%}" + ("  ← 準確率下降，提示不能上線" if diff < 0 else "")
        )


@app.command()
def events(
    model: Annotated[str | None, typer.Option(help="預設用 EXTRACT_MODEL")] = None,
    limit: Annotated[int | None, typer.Option(help="最多處理幾則新聞")] = None,
) -> None:
    """把還沒處理的即時新聞（72 小時內）聚類並抽取成事件，新事件接著算 impacts。
    回補的新聞用 events-backfill。"""
    from finance_monitor.budget import Budget
    from finance_monitor.db import get_engine
    from finance_monitor.embedding import Embedder
    from finance_monitor.events import EventPipeline

    pipeline = EventPipeline(get_engine(), _extractor(model, None), Embedder())
    summary = pipeline.run(limit=limit, budget=Budget.from_settings())
    typer.echo(
        f"處理 {summary.processed} 則：新事件 {summary.events}、重複 {summary.duplicates}、"
        f"無關 {summary.irrelevant}、不合格式 {summary.invalid}、拒答 {summary.refused}；"
        f"輸入 {summary.input_tokens:,} tokens、輸出 {summary.output_tokens:,} tokens"
    )
    if summary.event_ids:
        from finance_monitor.impacts import update_impacts

        result = update_impacts(pipeline.engine, summary.event_ids)
        typer.echo(f"影響映射：{result.with_impacts} 個事件有判斷，共 {result.impacts} 筆")
    if summary.error:
        typer.echo(f"中途停止：{summary.error}", err=True)
        raise typer.Exit(1)


@app.command("events-backfill")
def events_backfill(
    model: Annotated[str | None, typer.Option(help="預設用 EXTRACT_MODEL")] = None,
    limit: Annotated[int | None, typer.Option(help="這次最多送幾則進批次")] = None,
    wait: Annotated[
        bool, typer.Option("--wait", help="一直跑到全部做完：每隔一段時間取回批次、建事件、再送")
    ] = False,
    interval: Annotated[int, typer.Option(help="--wait 時每輪間隔幾分鐘")] = 10,
    yes: Annotated[bool, typer.Option("--yes", help="不再確認")] = False,
) -> None:
    """回補的新聞 → 事件，用 Message Batches 抽取（只給標題，費用是即時呼叫的一半）。

    每輪三步：取回已結束的批次、依時間先後建事件、標出重複報導並把其餘的送成批次。
    只處理新聞回補已經連續完成的日子；中斷後重跑會接著做。"""
    import time as time_module

    from finance_monitor import backfill_events as bf
    from finance_monitor.budget import Budget
    from finance_monitor.clock import TAIPEI, utc_now
    from finance_monitor.db import get_engine
    from finance_monitor.embedding import Embedder

    engine = get_engine()
    budget = Budget.from_settings()
    until = bf.backfill_until()
    if until is None:
        typer.echo("新聞回補還沒有完成任何一天（data/gdelt_backfill_done.txt）", err=True)
        raise typer.Exit(1)
    extractor = _extractor(model, None)
    embedder = Embedder()
    pending, in_flight = bf.pending_count(engine, until)
    typer.echo(
        f"新聞回補連續完成到 {until:%Y-%m-%d} 以前；還沒有抽取結果的回補新聞 {pending:,} 則"
        f"（其中 {in_flight:,} 則已在批次裡）。重複報導不呼叫 LLM，其餘用 {extractor.model} 的"
        " Message Batches 抽取"
    )
    if budget is not None:
        typer.echo(budget.status(engine, extractor.model).describe())
    if pending - in_flight > 0 and not yes:
        typer.confirm("要開始送出批次（呼叫 Claude API）嗎？", abort=True)

    while True:
        collected = bf.collect(engine, extractor)
        if collected.batches:
            typer.echo(
                f"取回 {collected.batches} 批：{collected.statuses}，失敗 {collected.failed}"
                f"（下次重送）、即時重跑 {collected.retried}"
            )
        built = bf.build(engine, until=until)
        typer.echo(
            f"建事件：{built.articles:,} 則，新事件 {built.events:,}、"
            f"加入既有事件 {built.attached:,}"
        )
        until = bf.backfill_until() or until  # 新聞回補可能又完成了幾天
        round_limit = limit
        out_of_budget = False
        if budget is not None:
            allowed = budget.backfill_requests(engine, extractor.model)
            out_of_budget = allowed == 0
            round_limit = allowed if limit is None else min(limit, allowed)
            typer.echo(budget.status(engine, extractor.model).describe())
        submitted = bf.submit(
            engine,
            extractor,
            embedder,
            until=until,
            limit=round_limit,
            progress=lambda s: typer.echo(
                f"  已看 {s.articles:,} 則：重複 {s.duplicates:,}、送出 {s.submitted:,}"
            ),
        )
        typer.echo(
            f"送出 {submitted.submitted:,} 則（{len(submitted.batch_ids)} 批），"
            f"重複 {submitted.duplicates:,}"
            + (f"；{submitted.stopped}" if submitted.stopped else "")
        )
        if not wait:
            break
        pending, in_flight = bf.pending_count(engine, until)
        if out_of_budget and in_flight == 0:
            resets_at = budget.status(engine, extractor.model).resets_at
            typer.echo(
                f"Claude API 預算已用完，等到 {resets_at.astimezone(TAIPEI):%Y-%m-%d %H:%M}（台北）"
                "額度重置後接著做"
            )
            time_module.sleep(max(0.0, (resets_at - utc_now()).total_seconds()) + 120)
            continue
        if pending == 0 and in_flight == 0 and bf.unbuilt_ok(engine) == 0:
            typer.echo("全部做完了")
            break
        if limit is not None and submitted.submitted == 0 and in_flight == 0:
            typer.echo("已送完 --limit 的則數")
            break
        typer.echo(f"等 {interval} 分鐘：待處理 {pending:,} 則，批次中 {in_flight:,} 則")
        time_module.sleep(interval * 60)


@app.command()
def impacts() -> None:
    """替還沒有目前版本判斷的事件計算受影響的標的（知識圖譜與因子路徑，不呼叫 LLM）。
    計分設定改了（model_version 變了）時用它補算；舊版本的判斷保留。"""
    from finance_monitor.db import get_engine
    from finance_monitor.impacts import model_version, update_impacts

    summary = update_impacts(get_engine())
    typer.echo(
        f"{model_version()}：算了 {summary.events} 個事件，{summary.with_impacts} 個有判斷，"
        f"共 {summary.impacts} 筆"
    )


@app.command("news-backfill")
def news_backfill(
    start: Annotated[str, typer.Option(help="起始日 YYYY-MM-DD（UTC）")],
    end: Annotated[
        str | None, typer.Option(help="結束日（不含），預設是最早一則即時 GDELT 新聞那天")
    ] = None,
    workers: Annotated[int, typer.Option(help="同時下載的檔案數")] = 4,
) -> None:
    """從 GDELT GKG 原始檔回補歷史新聞（每天 96 個檔、約 600 MB；中斷後重跑會跳過已完成的日子）。"""
    from datetime import date

    from finance_monitor.clock import utc_now
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.gdelt import GdeltBackfill, first_live_day

    engine = get_engine()
    end_day = date.fromisoformat(end) if end else first_live_day(engine) or utc_now().date()
    backfill = GdeltBackfill(engine, workers=workers)
    summary = backfill.run(
        date.fromisoformat(start),
        end_day,
        progress=lambda day, n: typer.echo(f"{day}：新增 {n} 則"),
    )
    typer.echo(
        f"完成 {summary.days} 天（先前已完成 {summary.skipped} 天），新增 {summary.articles:,} 則，"
        f"GDELT 缺檔 {summary.missing} 個"
    )
    if summary.failed_days:
        days = "、".join(str(d) for d in summary.failed_days)
        typer.echo(f"有檔案下載失敗、下次重跑會重抓的日子：{days}", err=True)
        raise typer.Exit(1)


@app.command()
def backtest(
    mode: Annotated[
        str, typer.Option(help="backfill（回補）或 live（上線後），分開統計")
    ] = "backfill",
    start: Annotated[str | None, typer.Option(help="事件時間起點 YYYY-MM-DD（台北）")] = None,
    end: Annotated[str | None, typer.Option(help="事件時間終點 YYYY-MM-DD（台北，不含）")] = None,
) -> None:
    """歷史回測：各「事件類型 × 路徑組」的命中率，和「照抄隔夜」基準比較。
    報告寫到 eval/backtest/。"""
    from datetime import date, datetime

    from finance_monitor.backtest import SampleWriter, report_dir, run_backtest, write_report
    from finance_monitor.clock import TAIPEI
    from finance_monitor.db import get_engine

    def _at(value: str | None) -> datetime | None:
        if value is None:
            return None
        return datetime.combine(date.fromisoformat(value), datetime.min.time(), TAIPEI)

    out = report_dir(mode)
    with SampleWriter(out / "samples.csv") as writer:
        bt = run_backtest(
            get_engine(), ingest_mode=mode, start=_at(start), end=_at(end), sink=writer.write
        )
    if not bt.results:
        typer.echo(f"沒有可回測的事件（{mode}）", err=True)
        raise typer.Exit(1)
    write_report(bt, out)
    for r in bt.results:
        total = [st for (_, g), st in r.groups.items() if g == "total"]
        n = sum(st.system.n for st in total)
        hits = sum(st.system.hits for st in total)
        base = sum(st.baseline.hits for st in total)
        if n:
            typer.echo(
                f"{r.graph}：{r.events_with_impacts} 個事件有判斷，可比較樣本 {n} 筆，"
                f"系統 {hits / n:.1%}、基準 {base / n:.1%}"
            )
    typer.echo(f"報告：{out}")


@app.command()
def serve(
    port: Annotated[int, typer.Option(help="埠號")] = 8000,
    reload: Annotated[bool, typer.Option(help="改程式自動重啟（開發用）")] = False,
) -> None:
    """啟動網站後端（只聽本機 127.0.0.1）。"""
    import uvicorn

    uvicorn.run(
        "finance_monitor.api.app:create_app",
        factory=True,
        host="127.0.0.1",
        port=port,
        reload=reload,
    )


@app.command()
def scheduler() -> None:
    """啟動排程（前景執行）。"""
    from finance_monitor import scheduler as sched

    sched.run()
