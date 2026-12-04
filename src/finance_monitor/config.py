from datetime import datetime
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_URL = f"sqlite:///{(ROOT / 'data' / 'finance_monitor.db').as_posix()}"


class Settings(BaseSettings):
    """從環境變數或專案根目錄的 .env 讀取設定。"""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    # SQLite 檔案；預設放在專案根目錄的 data/，不進版控
    database_url: str = DEFAULT_DATABASE_URL
    fred_api_key: str | None = None
    finmind_token: str | None = None
    # SEC EDGAR 與 BLS 要求 User-Agent 附聯絡信箱；不設定時略過這些 RSS
    contact_email: str | None = None
    # 事件抽取（Claude API）。EXTRACT_MODEL 空白時排程不抽取：先用 extract-eval 比較模型再設定
    anthropic_api_key: str | None = None
    extract_model: str | None = None
    extract_effort: str = "low"
    # Claude API 月預算（美元，budget.py）：空白時不限制。回補只能用到「預算 − 保留額」
    llm_monthly_budget_usd: float | None = None
    llm_live_reserve_usd: float = 10.0
    # 額度重置的時間（帶時區），之後每個月同一天同一時間重置；空白時用 UTC 每月 1 日
    llm_budget_reset_at: datetime | None = None
    # 警示（alerts.py）：觀察清單是台股代號，以逗號分隔；SMTP 沒設定時不寄
    alert_watchlist: str = ""
    alert_email_to: str | None = None
    alert_email_from: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_ssl: bool = False  # True：直接 SSL（通常是 465）；False：STARTTLS（通常是 587）
    site_url: str = "http://localhost:3000"  # 警示信裡的連結
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
