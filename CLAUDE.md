# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 專案現況

設計規格在 [docs/spec.md](docs/spec.md)，是唯一的依據：實作前先讀相關章節，實作與規格不一致時，先問使用者要改哪一邊。里程碑 1（資料基礎）與里程碑 2（知識圖譜與因子 v0）已完成；里程碑 3（事件抽取）的準確率已達標，測試集標註還待使用者確認。影響映射（系統架構第 3 階段，spec v0.16）已完成；里程碑 4（歷史回測，spec v0.17）的程式已完成，等回補 GDELT 新聞、抽取後跑回測。里程碑 5（網站 v1，spec v0.18–v0.19）：後端 API、前端四個頁面、隔夜快照與已反映程度、行事曆劇本、Email 警示已完成；警示要等回測分級寫入信心度「高」才會寄出。外資籌碼觀察（spec v0.26）：全市場的外資買賣超排行、布局候選、歷史驗證與 Email 警示，和新聞判斷分開；歷史從 2024-07-01 起（2 年驗證：布局候選看不出判斷力，門檻還沒調）。

只在 Windows 本機執行，不用 Docker。技術選型：Python 3.12（uv 管理）+ APScheduler 做擷取與排程；SQLite（WAL 模式，檔案在 `data/`，不需要安裝資料庫服務；不要引入需要編譯的擴充）；SQLAlchemy 2 + Alembic；Claude API 做事件抽取；FastAPI 後端；Next.js 前端（`web/`，Node.js 22）。第一次安裝見 [docs/setup-windows.md](docs/setup-windows.md)。

## 常用指令

```sh
cp .env.example .env               # 第一次：建立設定檔（可不改，預設資料庫是 data/finance_monitor.db）
uv sync                            # 安裝相依套件
uv run alembic upgrade head        # 套用 migration
uv run finance-monitor db-check    # 確認資料庫檔案、SQLite 版本與 migration 版本
uv run finance-monitor universe-sync                  # 因子、國際大廠、台股公司寫入 entities；兩份 seeds CSV 寫入 assets
uv run finance-monitor graph-sync                     # 主題與關係表（seeds/themes.csv、relations.csv）寫入知識圖譜
uv run finance-monitor tw-prices --start 2023-01-01   # 第一次回補台股行情（約兩小時，中斷後重跑會續抓）
uv run finance-monitor tw-prices                      # 從最後一筆資料往回 10 天更新（排程每天也會跑）
uv run finance-monitor market-prices                  # 因子代理指標與隔夜指標（約 10 秒，整段重抓）
uv run finance-monitor import-prices idx:SCFI scfi.csv # 匯入另外取得的歷史（欄位 date、close）
uv run finance-monitor news                           # 擷取一次新聞（GDELT 與 RSS；--only gdelt|rss）
uv run finance-monitor calendar                       # 同步經濟行事曆排程（CPI、非農需要 FRED_API_KEY）
uv run finance-monitor earnings                       # 同步 30 家國際大廠財報日（EDGAR 8-K 歷史＋Nasdaq 未來 60 天；歷史需要 CONTACT_EMAIL）
uv run finance-monitor overnight                      # 立刻抓一次隔夜快照（排程每個交易日台北 08:45）
uv run finance-monitor scenarios                      # 重算未來 8 天排定事件的劇本（排程每天台北 07:40）
uv run finance-monitor alerts --test                  # 寄測試信確認 SMTP（--dry-run 只顯示待寄的警示；排程每 5 分鐘寄）
uv run finance-monitor index-weights                  # 期交所加權指數權重（只有最新一天，排程每天累積）
uv run finance-monitor foreign-flows                  # 全市場行情、三大法人買賣超與外資持股（沒抓過時回補 6 個月；--start 指定起始日，2 年約 1 小時多）
uv run finance-monitor foreign-eval                   # 外資布局訊號的歷史驗證，報告寫到 eval/foreign/
uv run finance-monitor foreign-alerts --dry-run       # 觀察清單裡的布局候選警示（排程每個交易日 22:30 抓完資料後寄）
uv run finance-monitor exposures                      # 估計因子敏感度與照抄隔夜基準係數（每月一版，補齊還沒估過的月份；約 10 秒）
uv run finance-monitor extract-eval --model claude-haiku-5-5   # 用 100 則標註新聞評估事件抽取（--title-only 只給標題；需要 ANTHROPIC_API_KEY）
uv run finance-monitor events                         # 72 小時內還沒處理的新聞 → 聚類與抽取成事件（模型用 EXTRACT_MODEL 或 --model），新事件接著算 impacts
uv run finance-monitor impacts                       # 補算還沒有目前 model_version 判斷的即時事件（不呼叫 LLM）
uv run finance-monitor news-backfill --start 2024-07-01  # 回補 GDELT 歷史新聞（每天約 600 MB，2 年約 400 多 GB；中斷後重跑會續抓）
uv run finance-monitor events-backfill --wait         # 回補的新聞 → 事件（Message Batches；先顯示則數再確認，--limit 分段，中斷後重跑會接著做）
uv run finance-monitor backtest                       # 回測報告寫到 eval/backtest/（--mode live 看上線後的事件）
uv run finance-monitor scheduler   # 啟動排程
uv run finance-monitor serve       # 網站後端（127.0.0.1:8000；--reload 開發用）
cd web && npm install && npm run dev   # 網站前端（localhost:3000）；npm run build 會做型別檢查

uv run pytest                                          # 全部測試；資料庫測試自動用暫存目錄的 SQLite 檔
uv run pytest tests/test_migrations.py::test_impacts_are_immutable   # 單一測試
uv run pytest -m "not db"                              # 只跑不需要資料庫的測試
uv run ruff format . && uv run ruff check .            # 格式與 lint

uv run alembic revision --autogenerate -m "說明"        # 改 models.py 後產生 migration
```

## 程式結構

- `src/finance_monitor/db/models.py`：所有資料表，對應規格「資料庫結構」一節。改表一定要同時產生 Alembic migration。
- `migrations/versions/`：Alembic migration。只新增表的觸發器寫在 migration 的原生 SQL 裡，autogenerate 不會產生，新增同類表時要手動補（0003 是 batch 改表後重建觸發器的範例，0005 是 relations 加欄位後重建觸發器的範例）。`tests/test_migrations.py::test_migration_matches_models` 會檢查 models 與 migration 是否一致。
- `alembic.ini` 只能用 ASCII：Alembic 在中文版 Windows 用 cp950 讀它，放中文會出錯。
- `src/finance_monitor/scheduler.py`：排程工作在 `JOBS` 註冊；排程時區一律 UTC。
- `src/finance_monitor/clock.py`：時間工具。存入資料庫的時間一律帶時區並轉成 UTC，`to_utc` 會拒絕沒有時區的時間；ruff 的 DTZ 規則也會擋下 naive datetime。
- 資料庫是 SQLite，連線一律經過 `db/session.py` 的 `make_engine`（Alembic 與測試也是）：它打開外鍵檢查、WAL、等鎖時間，並讓 SAVEPOINT 與交易內 DDL 正常運作。不要直接 `create_engine`。
- SQLite 的型別約定（見 `models.py` 開頭）：時間欄位一律用 `db/types.py` 的 `UTCDateTime`（存 UTC 字串、拒絕 naive datetime）；主鍵用 `Integer`（`BigInteger` 不會自動編號）；清單用 `JSON`。
- SQLite 改表要用 Alembic batch 模式（`env.py` 已開 `render_as_batch`）。batch 模式會重建表，重建後原本的觸發器會消失，改到只新增的表時要在 migration 裡重建觸發器。
- `relations` 的觸發器逐欄列出「不能改的欄位」；替 `relations` 加欄位時要重建觸發器，`test_relations_trigger_locks_every_column` 會檢查。
- SQLite 同一時間只有一個寫入者：寫入交易要短，大量回補分批 commit。
- 寫入交易一律用 `db/session.py` 的 `write_session(engine)`（BEGIN IMMEDIATE）：普通 BEGIN 先讀後寫時，若中間有別的程序寫入，升級會立刻 `database is locked`、不等 busy_timeout（2026-12-04 新聞回補與事件抽取同時跑時發生）。只讀的 session 不要用它，以免長時間讀取擋住寫入。
- `seeds/tw_universe.csv`：股票池（0050＋0051 成分股＋spec 大廠名單的候選台股）與兩個台股指數，是股票池的唯一來源。由 `scripts/build_tw_universe.py` 產生，可手動改；改完執行 `universe-sync`。新加入的個股要用 `tw-prices --start ... --force` 回補歷史。
- `seeds/market_assets.csv`：因子代理指標與隔夜指標，`source`／`source_code` 指定來源（fred、yahoo、csindex、cbc、sse）。因子的代理指標用 `entity_id` 指向因子；9 個因子代碼在 `factors.py`，是固定分類。ADR 用 `tw_asset_id` 指向對應的台股（不寫入 assets，`universe.adr_underlyings` 讀取）。
- `src/finance_monitor/ingest/market_sources.py`、`market_prices.py`：市場指標的來源與寫入。每個序列一個請求拿整段歷史，每次整段重抓（Yahoo 的還原價會整段改變）。FRED 對自訂 User-Agent 的 Python 請求不回應，要用 httpx 預設值。
- `seeds/news_watchlist.csv`、`seeds/news_feeds.csv`：新聞的關鍵字名單（比對標題，`=` 開頭的詞區分大小寫）與官方 RSS 清單。`user_agent=contact` 的 feed（SEC、BLS）要在 .env 設 CONTACT_EMAIL 才會抓。
- `src/finance_monitor/ingest/news.py`、`gdelt.py`、`rss.py`：新聞的去重與寫入、GKG 原始檔輪詢、RSS 輪詢。first_seen_at 一律是系統實際看到的時間。
- `src/finance_monitor/ingest/calendar.py`：經濟行事曆的指標清單（`INDICATORS`）與各來源。未來的排程改期時會刪除舊列，但有實際值或被事件、劇本引用的不刪。
- `seeds/intl_companies.csv`、`src/finance_monitor/ingest/earnings.py`：30 家國際大廠（id 與 news_feeds 的 entity 欄一致；`universe-sync` 寫入 entities）與財報日。8-K 送件時間取代預估日期（前後 3 天內視為同一場，`sync_indicator` 的 `superseded_by`）；Nasdaq 只涵蓋 60 天，更晚的未來排程不刪（`confirmed_until`）。cik 空白的公司不抓 EDGAR。30 天內後面還有另一筆 2.02 的是預告或交車數（`split_preliminary`），不算財報日。
- `seeds/themes.csv`、`seeds/relations.csv`、`src/finance_monitor/graph.py`：知識圖譜。台股公司實體 id 是 `TW＋代號`（`universe.tw_entity_id`）。relations.csv 的 `to_name` 要和股票池名稱一致（防代號打錯）；非主題邊 direction 留空（方向由 `DIRECTION_RULES`），主題邊必填，以 themes.csv 的 `positive_means` 為準。`graph-sync` 只新增與填 valid_to。圖譜版本由 `mode` 決定：上線判斷用 as_of，回測用 current（現行圖譜）與對照組 evidence。第一版的邊是起草的，source_note 標「待確認」。
- `src/finance_monitor/exposures.py`：因子敏感度（factor_exposures，model = factor）。ρ、β 以因子方向為準（RISK 已對 VIX 取負號），不是以 regressor_id 指標為準。對齊用指標水準相減，美國時段因子取「日期早於 t」的最後一筆。只存 |t| ≥ 2；每月最後一個台股交易日一版，月底過 10 天才估；回測只能用 window_end + 10 天早於事件的版本，一律經過 `exposures_as_of`。
- `src/finance_monitor/abnormal.py`：異常報酬（上市對「扣除自身的加權指數」、上櫃對櫃買指數，β 用 t 之前 120 天），基準係數與之後的回測都經過 `load_abnormal_returns`。權重來自 `index_weights`（`ingest/index_weights.py` 抓期交所），沒有快照的日子依股價與指數漲跌推算。
- `src/finance_monitor/baseline.py`：「照抄隔夜」基準係數，費半、那斯達克 100 與個股本身的 ADR 對異常報酬（model = baseline，門檻與已反映程度用這組）和原始報酬（baseline_raw，只在回測報告對照）各迴歸一次。不論 t 值都存；`predict` 只用 |t| 最大的那一個指標。版本規則同因子，但要多 120 天歷史，第一版是 2024-07。
- 事件抽取（spec「LLM 事件抽取」v0.15）：
  - `candidates.py`：候選實體＝名稱或別名出現在標題、摘要裡的公司、國家、機構（`=` 開頭的別名區分大小寫）。別名來源：`seeds/intl_companies.csv`、`seeds/tw_aliases.csv`（台股英文名稱）、`seeds/agencies.csv`（國家與機構，中國是 CN）、`seeds/other_companies.csv`（30 家以外的常見公司；其中 10 家在 relations.csv 有起草的邊，其餘只用來辨識主角），都經 `universe-sync` 寫入 entities。主題與因子不比對，完整清單在提示裡。
  - `extraction_prompt.py`：規則、範例與 JSON schema。改這個檔（或 themes.csv）會改變 `prompt_version`，之後一定要重跑 `extract-eval` 和歷史最佳比較，下降就不能上線。`test_examples_follow_the_rules` 檢查範例本身合規。
  - `extraction.py`：呼叫 Claude API（structured outputs、系統提示快取、Opus／Sonnet 開 server-side fallback），`validate` 檢查規則；不合規則重跑一次，再失敗 invalid。測試用假的 client（`client.beta.messages.create`）。
  - `events.py`：新聞 → 事件。72 小時內相似度 ≥ 0.86 的視為同一報導（duplicate，不呼叫 LLM）；新穎度、可信度規則在檔頭。每則新聞在 `extractions` 留一筆，沒有紀錄的才是「待處理」。API 錯誤時整輪停下、下一輪續做。`run(backfill=True)` 處理回補的新聞（不限 72 小時，每 `CHUNK` 則一批）。
  - `embedding.py`：fastembed 的 bge-small-en-v1.5，模型下載到 `data/models/`；測試用假的 embedder，不下載。
  - `extraction_eval.py`、`eval/extraction_testset.csv`：測試集與評分（「完全正確」的定義在檔頭）。結果寫到 `eval/results/`，`history.csv` 依 testset 雜湊區分版本。測試集標註由 Claude 起草，status 欄「待確認」的要使用者確認。
  - 排程的 `events_poll` 只有在 `.env` 設了 `ANTHROPIC_API_KEY` 與 `EXTRACT_MODEL` 才會抽取。
- `src/finance_monitor/budget.py`：Claude API 月預算（spec v0.21，額度每月 100 美元、不再加值）。每次呼叫的費用記在 `extractions.cost_usd`（價格表 `PRICES`，換模型或改價要更新）；`events`、`events_poll`、`events-backfill` 都會檢查 `LLM_MONTHLY_BUDGET_USD`，回補只能用到預算減 `LLM_LIVE_RESERVE_USD`，用完就停，`--wait` 會等到額度重置（`LLM_BUDGET_RESET_AT`，之後每月同一時間）再接著做。新增呼叫 Claude API 的程式也要記費用並檢查預算。
- `src/finance_monitor/backfill_events.py`：回補新聞 → 事件（spec v0.20），用 Message Batches。三個階段：`submit`（依時間標出重複報導、其餘送批次）、`collect`（取回結果、不合規則即時重跑）、`build`（依時間建事件，進度在 `pipeline_cursors`，碰到批次沒取回的就停）。批次記在 `llm_batches`，還沒取回的批次裡的新聞不重送。只處理 `data/gdelt_backfill_done.txt` 連續完成的日子。`Extractor.prepare`／`request_params`／`complete(first=...)` 讓即時呼叫與批次共用檢查與重跑。
- `src/finance_monitor/impacts.py`：影響映射（spec「個股映射」第三步 v0.16）。事件 → 圖譜路徑（主角、主題，經 `graph_paths`）與因子路徑（`usable_window_end` 當時的 ρ）→ 每檔標的的分數，寫入 `impacts`（加總）與 `impact_paths`（各路徑，回測依關係類型分組用；兩張表都只新增）。主題與因子路徑用 |surprise| × 事件方向，主角路徑用 surprise 本身。`compute_impacts` 不寫資料庫，回測直接呼叫（`graph="current"`／`"evidence"`）；回補事件不寫入 impacts。計分設定（權重、規則表、可信度係數等）的雜湊是 `model_version`，公式本身改了要把 `FORMULA_VERSION` 加一。信心度在回測完成前一律 low。因子路徑在判斷裡不計分（`FACTOR_WEIGHT = 0`，spec v0.25；回測中對異常報酬沒有判斷力），路徑照樣列出；`compute_impacts(factor_weight=...)` 讓行事曆劇本繼續用 0.5。
- `src/finance_monitor/backtest.py`：歷史回測（spec「回測的實作」v0.17）。樣本是事件 × 標的 × 路徑組（加上 total），`reaction_day` 做台股時間對齊與新聞時間三組，`BaselineBook` 依版本快取基準係數（`baseline.predict_from`）。統計單位是「個股 × 反應日」（v0.22）：同一天的事件分數加總成淨方向，事件類型 × 路徑組只取和淨方向一致的；只用有基準預測的，系統與基準在同一批上比較。樣本依反應日先後進 `Tally`，一天結束才合併。信心度分級（`confidence_level`）除了樣本數與命中率，還看天數、逐日命中率與隨機基準（`Stats.chance`：同樣的看多／看空比例隨機配對的期望命中率，v0.23–v0.24）；系統的判斷七成以上看空，命中率要和隨機基準比才看得出有沒有判斷力。開盤後漂移用 `abnormal.load_abnormal_returns(..., with_open=True)` 的開盤到收盤異常報酬。
- `src/finance_monitor/ingest/gdelt.py` 的 `GdeltBackfill`：GKG 原始檔回補，多執行緒下載、主執行緒以日為單位寫入，進度記在 `data/gdelt_backfill_done.txt`。回補新聞 ingest_mode = backfill、first_seen_at = GDELT 收錄時間（`store_articles(first_seen_at=None)`）；即時輪詢只看 live 的新聞。
- `scripts/backfill/`：手動跑 2 年回補的 PowerShell 腳本，依序是 `1-news.ps1`（新聞，不花 API 費用）、`2-events.ps1`（事件抽取，受月預算限制，同一時間只能跑一個）、`3-after.ps1`（補抓、更新行情與係數、跑回測）；輸出同時寫到 `data/*.log`。檔案要保留 UTF-8 BOM，Windows PowerShell 5.1 才讀得懂中文。
- `scripts/analysis/`：計分選項分析的腳本。`scoring_options.py` 讀回測的 samples.csv 比較各種路徑與事件篩選的判斷力（lift、IC、多空價差，分校正期與驗證期）；`factor_checks.py` 檢查事件的因子方向和因子實際變動是否一致，以及 ρ 的預測上限。調整計分設定前先跑這兩支，只能依校正期挑選。`relations_review.py` 依被事件用到的次數排出圖譜的邊的確認順序（`docs/analysis/relations-review.md`）。
- `seeds/overnight_assets.csv`、`src/finance_monitor/ingest/overnight.py`：隔夜快照（spec v0.19）。已在 market_assets.csv 的標的只填 id 與來源，只在快照出現的（台指期夜盤 fut:TX、那斯達克期貨 fut:NQ）要填齊標的欄位，由 `universe-sync` 寫入 assets；列的順序是頁首的顯示順序。迴歸變數的 ref_close 和基準係數的時間對齊相同（「日期早於前一個台股交易日」的最後一筆收盤），前一個台股交易日取夜盤所屬的交易日與 prices 最後一天中較晚的。期交所夜盤用 `ThrottledClient.post_json`。
- `src/finance_monitor/reflection.py`：已反映程度（mostly／partial／not_yet），畫面即時計算、不寫入資料庫。用事件之後、反應日開盤前的最後一批快照，β 取 baseline（|t| 最大的指標），σ 取反應日前 250 天的日異常報酬。
- `src/finance_monitor/scenarios.py`：行事曆劇本。總經用 `ingest/calendar.py` 的 `Indicator.factors`（「高於預期」的方向，起草的，最多 2 個），財報走圖譜；結果不變時不寫入。`calendar_scenarios` 是快取，排程改期時連同劇本刪除（`sync_indicator`）。
- `src/finance_monitor/alerts.py`：Email 警示。觀察清單與 SMTP 在 .env（ALERT_WATCHLIST、ALERT_EMAIL_TO、SMTP_*），沒設定時不寄。條件：信心度 high、新穎度 ≥ 0.8、24 小時內的即時事件；`alerts` 表記錄已寄的（事件 × 標的只寄一次），寄失敗下一輪重寄。測試用假的 sender。
- `src/finance_monitor/api/`：網站後端（spec「網站 v1 的實作」v0.18）。`app.py` 的 `create_app(engine)` 建立 FastAPI（測試傳入暫存資料庫），`queries.py` 是各頁的查詢，`schemas.py` 是回應格式（前端 `web/src/lib/types.ts` 要跟著改）。事後走勢經過 `market.py` 的 `outcomes`，和回測共用 `backtest.SampleBuilder`；`MarketCache` 依行情與係數的版本快取異常報酬。唯一的寫入是 reviews。
- `web/`：Next.js（App Router）前端，頁面是伺服器元件、每次向後端取最新資料（`src/lib/api.ts`，後端位址用 `NEXT_PUBLIC_API_BASE`）；只有同意／不同意按鈕是客戶端元件，直接 POST 到後端（後端的 CORS 只允許 localhost:3000）。不用 UI 套件，線圖是手寫的 SVG。介面文字不用「買進」「賣出」「目標價」，頁尾有非投資建議的說明。
- 外資籌碼觀察（spec「外資籌碼觀察」v0.26），和新聞判斷分開、不寫入 impacts：
  - `ingest/chip_sources.py`、`ingest/chips.py`：全市場普通股（代號 4 碼、不是 0 開頭）的日行情、三大法人買賣超、外資持股，以代號為鍵存在 tw_stocks 等表、不放進 assets。進度在 chip_fetches（rows = 0 是休市）。櫃買中心三大法人表的欄位名稱重複，只能依位置取，先核對欄位與加總。日報酬用參考價（ref_price；櫃買中心除權息日用前一天的 next_ref）。
  - `foreign_flows.py`：排行與布局候選。條件與門檻在 `Rules`（事先訂的，要調整先跑 foreign-eval、只依校正期挑選）；畫面、警示、歷史驗證都經過 `compute_features`。用 pandas 寬表（日期 × 代號）。
  - `foreign_eval.py`：t+1 開盤進場、持有 5／20 日，減同市場等權平均；勝率和隨機基準比，另列不重疊 t 值；組間差（買超 − 賣超前 30 名等）扣掉兩組共同的大型股效果。
  - `flow_alerts.py`：和新聞警示共用觀察清單與 SMTP；同一檔 20 個交易日只寄一次（flow_alerts 表）。`api/foreign.py` 是外資頁的查詢（`FlowCache` 依 chip_fetches 快取），前端在 `web/src/app/foreign/`。
- `src/finance_monitor/ingest/tw_sources.py`：證交所與櫃買中心的介面與解析。欄位一律依名稱取值（兩個交易所都改過欄位）。證交所限速每 3 秒一個請求，不要調快，否則會被暫時封鎖 IP。
- `src/finance_monitor/ingest/tw_prices.py`：行情寫入、斷點續抓與 adj_close。adj_close 由 `price_adjustments`（交易所公告的參考價）往回調整算出，只能用來算報酬；還原後單日漲跌超過 11% 會警告，通常是漏了價格調整。
- 測試：`tests/conftest.py` 的 `migrated_engine` 在 pytest 暫存目錄建新的 SQLite 檔並升級到最新 migration，不會碰到正式資料庫；`fresh_engine` 每個測試各給一個全新的資料庫。擷取的測試用假的來源，不連網。

## 架構上不能違反的原則

系統把國際英文新聞轉成「可能受影響的台股、方向、信心度」，分五個階段：擷取與去重 → 事件抽取與聚類 → 影響映射 → 信心度與基準比較 → 呈現與警示。各階段的分工是刻意設計的，不要混在一起：

- **LLM 只負責抽取**：把新聞填成固定 JSON（事件類型、實體、因子、surprise、evidence）。實體只能從候選名單選，不在名單裡的放進 `unknown_entities`；因子只能從固定的 9 個因子中選，最多 2 個。LLM 不挑個股、不給信心度。有共識預期、市場隱含機率或財測可比時，surprise 由系統計算，不用 LLM 的值（記在 `surprise_source`）。
- **受影響的個股由兩條路徑計算，最多一層**：
  - 圖譜路徑：「國際公司或主題 → 關係 → 台股」。方向由「事件類型 × 關係」方向規則表決定，主題曝險邊則看邊上設定的方向。
  - 因子路徑：「事件 → 因子 → 台股」。敏感度是個股報酬對因子的單變量相關係數 ρ（只取 |t| ≥ 2），從歷史行情估計，不是人工建邊。美國時段的因子要用前一個美國交易日的變動對台股當日報酬迴歸。
  - v0.25 起因子路徑在新聞事件的判斷裡只顯示、不計分（回測中對異常報酬沒有判斷力，見 [docs/analysis/2026-12-05-scoring-options.md](docs/analysis/2026-12-05-scoring-options.md)）；行事曆劇本仍用它排序。要恢復計分得先用回測證明有判斷力。
  - 每條路徑都要能產生一句人看得懂的 `path_explain`。
- **預測對象是 `asset_id`，不是台股代號**：所有標的與市場指標都放在 `assets` 表。第一版只預測台股，但不要寫死只能處理台股的邏輯，第二版要加入新台幣等其他資產。
- **系統必須和「照抄隔夜」基準比較**：台灣夜間的新聞，隔夜美股、ADR、期貨通常已經反應。方向命中率一律在同一批樣本上和基準比較；另外看開盤後漂移（第一個開盤價到第 5 日收盤）。信心度「高」不能低於基準。
- **信心度來自歷史回測**：依「事件類型 × 關係類型」分組統計異常報酬的方向命中率（因子曝險再依因子細分），不是模型給的分數。
- **事件聚類不用 LLM**：用文字向量相似度加 72 小時時間窗。
- **`impacts`、`relations`、`factor_exposures` 只新增、不修改**：`impacts` 記錄 `model_version` 與 `graph_as_of`；`relations` 用 `valid_from`／`valid_to` 保留歷史版本，唯一允許的 UPDATE 是把 `valid_to` 從空值填上；`factor_exposures` 用 `window_end` 區分版本。這些規則由資料庫觸發器強制，不要為了方便而移除。
- **避免前視偏差**：所有時間一律存 UTC，並記錄 `first_seen_at`；判斷與回測只能用這個時間點以前的資料，包括當時已估好的敏感度，以及 ALFRED 的當時公布值（不用事後修正值）。權重只用前 70% 的歷史期間調整，最後 30% 留作驗證。
- **台股時間對齊**：台股 13:30 收盤，收盤後（以及開盤前）的新聞從下一個交易日起算，基準是前一個收盤價，開盤跳空也算在內。盤中新聞要標記，和盤後新聞分開統計。
- **固定的分類**：事件類型代碼（EARN、ORDER、CAPEX、TRADE、GEO、MACRO、COMM、REG、SUPPLY）與關係類型是固定的，改動會讓過去的回測統計失效，要先和使用者確認。
- **提示的回歸測試**：每次修改抽取提示，都要用同一組 100 則標註新聞重跑，準確率不能下降。

## 限制與已決定事項

- 網站自用，不對外公開、不收費。這和證券投資顧問法的風險評估有關：不要加入「買進」「賣出」「目標價」等推介用語或對外分享功能。若需求改變，先提醒使用者重新評估法規。
- 新聞只用免費來源：GDELT、大廠 IR 新聞稿、央行與政府官網 RSS。對外顯示只用標題、自寫摘要與原文連結，不轉載全文。
- GDELT 即時與回補都用 GKG 原始檔（DOC API 從本機連不上，v0.8 決定）；回補 2 年也可用 BigQuery。

## Git 分支流程

- `dev` 是主要開發分支。
- 新功能從 `dev` 開分支出去開發，完成後 merge 回 `dev`。不要直接在 `dev` 或 `main` 上開發。

## 修改規格的慣例

- 規格用繁體中文撰寫。
- 有實質修改時，提升標題的版本號，並在文件最後的「修改紀錄」新增一節。
- 使用者做出的決定，記在「已決定事項」，並附上日期。
