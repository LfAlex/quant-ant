"""运行配置：pydantic-settings 从环境变量与 .env 加载。"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="QUANT_",
        extra="ignore",
    )

    database_url: str = Field(description="PostgreSQL DSN")
    data_dir: Path = Path("data")
    log_level: str = "INFO"
    timezone: str = "Asia/Shanghai"
    dingtalk_webhook_url: str | None = None


@lru_cache
def get_settings() -> Settings:
    # 字段运行时由环境变量填充，类型检查器无法感知必填约束已满足
    return Settings()  # type: ignore[call-arg]
