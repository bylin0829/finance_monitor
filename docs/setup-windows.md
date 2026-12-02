# Windows 開發環境安裝

只需要做一次。指令都在 PowerShell 執行。

資料庫用 SQLite，是專案裡的一個檔案（預設 `data/finance_monitor.db`），不需要另外安裝資料庫服務。

## 1. 設定專案並建立資料表

在專案根目錄：

```powershell
Copy-Item .env.example .env        # 已經有 .env 就略過；資料庫位置用預設值就不必改
uv sync
uv run alembic upgrade head        # 第一次執行會建立 data/finance_monitor.db
uv run finance-monitor db-check    # 應顯示資料庫檔案、SQLite 版本（journal_mode=wal）與 migration 版本 0001
uv run pytest                      # 包含資料庫測試（用暫存檔，不影響正式資料），應全部通過
```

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
