from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_URL = f"sqlite:///{(ROOT / 'data' / 'finance_monitor.db').as_posix()}"


class Settings(BaseSettings):
    """從環境變數或專案根目錄的 .env 讀取設定。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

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
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
