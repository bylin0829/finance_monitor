# Windows 開發環境安裝

只需要做一次。指令都在 PowerShell 執行。

資料庫用 SQLite，是專案裡的一個檔案（預設 `data/finance_monitor.db`），不需要另外安裝資料庫服務。

## 1. 設定專案並建立資料表

在專案根目錄：

```powershell
Copy-Item .env.example .env        # 已經有 .env 就略過；資料庫位置用預設值就不必改
uv sync
uv run alembic upgrade head        # 第一次執行會建立 data/finance_monitor.db
uv run finance-monitor db-check    # 應顯示資料庫檔案、SQLite 版本（journal_mode=wal）與 migration 版本 0002
uv run pytest                      # 包含資料庫測試（用暫存檔，不影響正式資料），應全部通過
```

## 2. 建立股票池並回補台股行情

```powershell
uv run finance-monitor universe-sync                  # seeds/tw_universe.csv 寫入 assets 表
uv run finance-monitor tw-prices --start 2023-01-01   # 約兩小時；中斷後重跑同一個指令會從斷點繼續
uv run finance-monitor market-prices                  # 因子代理指標與隔夜指標，約 10 秒
```

證交所限制請求頻率，回補時每 3 秒才發一個請求，不要同時開兩個回補。結束時若列出「還原後單日漲跌超過 11%」，代表那一天的價格基準變了卻沒有對應的除權息、減資或變更面額資料，需要人工確認。

之後由排程（`uv run finance-monitor scheduler`）自動更新：台股行情每個平日台北 16:00，市場指標每天台北 06:30。也可以手動執行 `tw-prices` 或 `market-prices`。

SCFI（貨櫃運價）的免費來源只有本週與上週，歷史會從第一次執行起每週累積。若另外取得歷史資料，整理成 `date,close` 兩欄的 CSV 後用 `uv run finance-monitor import-prices idx:SCFI 檔名.csv` 匯入。

## 3. 新聞擷取

```powershell
uv run finance-monitor news   # 擷取一次：GDELT 最近 1 小時與所有官方 RSS
```

排程每 5 分鐘輪詢一次 GDELT 與 RSS。SEC 申報與 BLS 的 RSS 要求在 User-Agent 附聯絡信箱：在 `.env` 設定 `CONTACT_EMAIL=你的信箱` 才會抓，沒設定就略過。關鍵字名單在 `seeds/news_watchlist.csv`，命中太多雜訊時可以加排除詞。

## 4. 經濟行事曆

```powershell
uv run finance-monitor calendar   # 同步美國 CPI、非農、GDP、PCE、ISM 製造業與 FOMC 的發布排程
```

CPI 與非農的排程來自 FRED，需要免費的 API 金鑰：到 https://fred.stlouisfed.org/docs/api/api_key.html 申請後，在 `.env` 設定 `FRED_API_KEY=金鑰`。沒設定時這兩個指標會略過，其他照常同步。排程每天台北 07:00 自動同步。

### 大廠財報日

```powershell
uv run finance-monitor universe-sync   # 先把 30 家國際大廠寫入 entities
uv run finance-monitor earnings        # 同步財報日：歷史（SEC 8-K）與未來 60 天（Nasdaq）
```

歷史財報日要用 SEC EDGAR，需要在 `.env` 設定 `CONTACT_EMAIL`（沒設定就只抓 Nasdaq 的未來日期）。未來日期是預估時間，公司送出 8-K 後會自動換成實際時間。三星、SK hynix、Maersk、Hapag-Lloyd、Adidas、Airbus 沒有美國掛牌，ASML 與 GlobalFoundries 不送 8-K，這幾家目前沒有歷史資料。排程每天台北 07:10 自動同步。

## 5. 因子敏感度與照抄隔夜基準

```powershell
uv run finance-monitor index-weights   # 期交所加權指數成分股權重（異常報酬扣除個股本身時用）
uv run finance-monitor exposures       # 估計每檔台股對 9 個因子的敏感度與照抄隔夜基準係數（每月一版）
```

要先回補台股行情與市場指標。第一次會回推每個月的版本（因子從 2024-01、基準從 2024-07 起），約 10 秒；之後排程每天台北 07:30 檢查，月底過 10 天才估新的一版。FREIGHT（SCFI）要累積滿 52 週才有敏感度，在那之前會顯示略過。

期交所的權重頁只有最新一天，排程每天台北 07:20 抓一次累積。第一次執行 `exposures` 前先跑一次 `index-weights`，否則上市個股的異常報酬不會扣除個股本身。

## 6. 知識圖譜

```powershell
uv run finance-monitor universe-sync   # 台股公司也要先成為實體
uv run finance-monitor graph-sync      # seeds/themes.csv 與 seeds/relations.csv 寫入知識圖譜
```

改過兩份 CSV 後重跑 `graph-sync`。同步只新增與關閉邊，不會覆蓋：改過內容的邊會關閉舊的、另新增一筆，所以重跑沒有副作用。第一版的邊是起草的，source_note 標「待確認」，確認後改 CSV 的 verified_at 與 source_note 再同步。

## 7. 事件抽取

事件抽取用 Claude API。到 https://console.anthropic.com/ 建立 API 金鑰，在 `.env` 設定 `ANTHROPIC_API_KEY=金鑰`。

```powershell
uv run finance-monitor universe-sync   # 國家與機構、台股公司的英文名稱寫入 entities（候選實體比對用）
uv run finance-monitor graph-sync      # 主題要先在 entities 裡
uv run finance-monitor extract-eval --model claude-haiku-5-5 --limit 5   # 試跑 5 題
uv run finance-monitor extract-eval --model claude-haiku-5-5             # 100 題測試集
uv run finance-monitor extract-eval --model claude-haiku-5-5 --title-only
```

`extract-eval` 用 `eval/extraction_testset.csv` 的 100 則標註新聞量測準確率（目標 ≥ 85%），逐則結果與摘要存在 `eval/results/`。測試集的標註是 Claude 起草的，請逐則檢查，正確的把 status 改成「已確認」、錯的直接改標註；全部確認前，準確率只能當參考。

依 Opus 5.5、Sonnet 5.5、Haiku 5.5 的結果選定模型後，在 `.env` 設定 `EXTRACT_MODEL=模型名稱`，排程才會每 5 分鐘把新進的新聞抽取成事件；也可以手動執行 `uv run finance-monitor events`。沒設定 `EXTRACT_MODEL` 時排程不抽取，不會花費 API 費用。

事件聚類用本機的文字向量模型（約 70MB），第一次執行時自動下載到 `data/models/`。

## 8. 歷史回測

```powershell
uv run finance-monitor news-backfill --start 2024-07-01   # GDELT 歷史新聞；約 500 GB 下載、一天以上，中斷後重跑會續抓
uv run finance-monitor events-backfill --wait             # 回補的新聞 → 事件（Message Batches；會先顯示則數，確認後才呼叫 API）
uv run finance-monitor backtest                           # 報告寫到 eval/backtest/
```

基準係數從 2024-07 才有，所以從 2024-07-01 回補，樣本最多。

## 9. 網站

網站分兩個程序：後端（FastAPI，埠 8000）與前端（Next.js，埠 3000），都只聽本機。前端要先安裝 Node.js 22（https://nodejs.org/ 的 LTS 版）。

```powershell
uv run finance-monitor serve        # 後端，另開一個 PowerShell 視窗
cd web
npm install                         # 第一次
npm run dev                         # 開發用；或 npm run build 後 npm run start
```

瀏覽器開 http://localhost:3000 。後端不在 8000 埠時，啟動前端前設定 `$env:NEXT_PUBLIC_API_BASE="http://127.0.0.1:埠號"`（`npm run build` 時就會寫進去）。

## 備份

先停掉排程與網站，再複製 `data/` 整個資料夾。執行中複製可能拿到不完整的檔案；需要在執行中備份時，用：

```powershell
uv run python -c "import sqlite3; sqlite3.connect('data/finance_monitor.db').backup(sqlite3.connect('backup.db'))"
```

## 常見問題

- **`database is locked`**：另一個程序寫入太久，超過 30 秒的等鎖時間。通常是大量回補沒有分批 commit。
- **`data/` 旁邊多了 `-wal`、`-shm` 檔**：WAL 模式的正常檔案，不要刪除；備份時要和 `.db` 一起複製（或用上面的 backup 指令）。
- **時區**：資料庫裡的時間一律是 UTC。寫入沒有時區的 `datetime` 會直接報錯，避免把台北時間誤當 UTC。
- **舊的 `.env` 還是 PostgreSQL 網址**：把 `DATABASE_URL` 那行刪掉（用預設位置），或改成 `sqlite:///` 開頭的路徑，否則程式會拒絕啟動。
