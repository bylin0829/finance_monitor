from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """從環境變數或專案根目錄的 .env 讀取設定。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://fm:fm@localhost:5432/finance_monitor"
    # 資料庫測試用，測試開始時會被清空重建
    test_database_url: str | None = None
    fred_api_key: str | None = None
    finmind_token: str | None = None
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
