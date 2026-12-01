# Windows 開發環境安裝

只需要安裝一次。指令都在 PowerShell 執行。

## 1. 安裝 PostgreSQL 17

```powershell
winget install --id PostgreSQL.PostgreSQL.17 --interactive
```

`--interactive` 會開啟安裝精靈：

- 設定超級使用者 `postgres` 的密碼，記下來，第 2 步要用。
- 埠號維持 5432。
- 最後的 Stack Builder 不需要，取消勾選。

裝好後 PostgreSQL 以 Windows 服務常駐，開機自動啟動，不必手動開。

## 2. 建立專案用的帳號與資料庫

```powershell
$psql = "C:\Program Files\PostgreSQL\17\bin\psql.exe"
& $psql -U postgres -c "CREATE ROLE fm LOGIN PASSWORD 'fm' CREATEDB;"
& $psql -U postgres -c "CREATE DATABASE finance_monitor OWNER fm;"
```

每行都會要求輸入 `postgres` 的密碼。`fm` 帳號需要 CREATEDB 權限，因為測試會自己清空重建測試資料庫（`finance_monitor_test`）。

## 3. 設定專案並建立資料表

在專案根目錄：

```powershell
Copy-Item .env.example .env        # 已經有 .env 就略過
uv sync
uv run alembic upgrade head
uv run finance-monitor db-check    # 應顯示 PostgreSQL 版本與 migration 版本 0001
uv run pytest                      # 包含資料庫測試，應全部通過
```

## 常見問題

- **`password authentication failed for user "fm"`**：第 2 步沒有執行成功，或 `.env` 的 `DATABASE_URL` 密碼和第 2 步設的不同。
- **`connection refused`**：PostgreSQL 服務沒有啟動。到「服務」找 `postgresql-x64-17`，設為自動並啟動。
- **時區**：Windows 版 PostgreSQL 預設用本機時區（台北），但程式連線時固定設成 UTC，存入的時間不受影響。
