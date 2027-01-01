"""运行配置：pydantic-settings 从环境变量与 .env 加载。"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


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
    backtest_cost_limit: float = Field(default=0.20, gt=0, allow_inf_nan=False)
    backtest_cost_strict: bool = False
    timezone: str = "Asia/Shanghai"
    dingtalk_webhook_url: str | None = None
    dingtalk_secret: str | None = None
    wecom_webhook_url: str | None = None
    feishu_webhook_url: str | None = None
    feishu_secret: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_use_ssl: bool = True
    smtp_starttls: bool = False
    notify_email_from: str | None = None
    notify_email_to: list[str] = Field(default_factory=list)
    notify_webhook_url: str | None = None
    notify_routes: dict[str, list[str]] = Field(
        default_factory=dict, description="事件类型 → 通道名列表；留空=所有已配置通道"
    )
    notify_dedupe: bool = True
    strategy_webhooks: dict[str, str] = Field(
        default_factory=dict, description="策略名 → 钉钉机器人 webhook（一策略一机器人）"
    )
    clickhouse_host: str | None = None
    clickhouse_port: int = 8123
    clickhouse_database: str = "quant"
    clickhouse_user: str = "default"
    clickhouse_password: str | None = None
    clickhouse_minute_table: str = "minute_bar"
    clickhouse_indicator_table: str = "indicator_daily"
    clickhouse_secure: bool = False
    redis_url: str | None = None
    minute_cache_ttl: int = 300
    baostock_user_id: str | None = None
    baostock_password: str | None = None
    # 新闻/公告（票 62）：默认全关；密钥只读环境变量，不落库、不进日志
    news_providers: Annotated[list[str], NoDecode] = Field(default_factory=list)
    serpapi_key: str | None = None
    searxng_base_url: str | None = None
    bocha_key: str | None = None
    tavily_key: str | None = None
    news_lookback_days: int = 3
    news_max_items: int = 20
    # 社区舆情（票 67）：默认全关；只采公开页面，不登录、不放账号凭证
    social_platforms: Annotated[list[str], NoDecode] = Field(default_factory=list)
    social_crawl_enabled: bool = False
    social_taoguba_qps: float = 0.5
    social_ths_qps: float = 0.2
    # 票 70：同花顺快路径接口需本地有头浏览器录制 XHR 后填入；留空走浏览器 DOM 兜底
    social_ths_api_url: str | None = None
    social_ths_headless: bool = True
    social_ths_wait_selector: str | None = None
    social_ths_browser_channel: str | None = "chrome"
    # 热榜每轮为前 N 帖拉评论（0 关闭）；评论数上限走接口 limit。
    social_ths_comment_posts: int = 3
    social_ths_comment_limit: int = 10
    social_crawl_window: str = "08:00-23:30"
    social_symbols_limit: int = 60
    social_pages: int = 3
    social_lookback_days: int = 3
    # AI 研究（票 111）：总开关默认关闭，关闭时 /api/lab 全部 503
    research_ai_enabled: bool = False
    research_shadow_enabled: bool = False
    rollout_enabled: bool = False
    rollout_max_targets: int = Field(default=50, ge=1, le=500)
    rollout_include_cross_owner: bool = False
    rollout_allow_atomic: bool = False
    research_model_enabled: bool = False
    research_publish_enabled: bool = False
    research_input_cny_per_million: float = Field(default=0, ge=0, allow_inf_nan=False)
    research_output_cny_per_million: float = Field(default=0, ge=0, allow_inf_nan=False)
    # AI 研究试验 worker（票 109）：并发 1、单任务超时 1800 秒，超时即失败不留 running
    research_trial_concurrency: int = Field(default=1, ge=1, le=4)
    research_trial_timeout_seconds: int = Field(default=1800, ge=1)

    @field_validator("social_platforms", mode="before")
    @classmethod
    def _split_social_platforms(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip().lower() for item in value.split(",") if item.strip()]
        return value

    @field_validator("news_providers", mode="before")
    @classmethod
    def _split_news_providers(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip().lower() for item in value.split(",") if item.strip()]
        return value


@lru_cache
def get_settings() -> Settings:
    # 字段运行时由环境变量填充，类型检查器无法感知必填约束已满足
    return Settings()  # type: ignore[call-arg]
