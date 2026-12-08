from datetime import time
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LLM_CALLS_PER_DAY = 500


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    gatecrawler_base_url: str = "http://127.0.0.1:8000"
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_thinking: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_proxy: str = ""
    db_path: str = "data/ideascout.db"
    log_level: str = "INFO"
    daily_run_time: time = time(9)
    daily_query_budget: int = Field(default=16, ge=0)
    platforms: str = "dy,wb,zhihu,tieba"
    analyze_comments: bool = True
    max_comment_signals_per_day: int = Field(default=100, ge=0)
    max_llm_calls_per_day: int = Field(default=DEFAULT_LLM_CALLS_PER_DAY, ge=0)
    dev_unlimited_llm_calls: bool = False
    min_core_signals_to_score: int = Field(default=2, ge=1)
    digest_top_n: int = Field(default=8, ge=0)
    digest_category_quotas: str = "algorithm:2,ai:2,other:4"
    digest_category_max: int = Field(default=3, ge=1)
    digest_theme_max: int = Field(default=2, ge=1)
    digest_algo_subtype_max: int = Field(default=1, ge=1)
    digest_agent_max: int = Field(default=1, ge=1)
    digest_progress_max: int = Field(default=3, ge=0)
    digest_min_new_signals: int = Field(default=2, ge=0)
    digest_min_new_ratio: float = Field(default=0.5, ge=0, le=1)
    score_weights: str = ""
    retention_raw_days: int = Field(default=14, ge=1)
    retention_runs_days: int = Field(default=180, ge=1)
    retention_opportunities_days: int = Field(default=365, ge=1)
    vacuum_interval_days: int = Field(default=7, ge=0)
    db_size_warn_mb: int = Field(default=300, ge=0)

    @field_validator("daily_run_time")
    @classmethod
    def validate_daily_run_time(cls, value: time) -> time:
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("DAILY_RUN_TIME 请使用本机时间 HH:MM")
        return value

    @property
    def llm_daily_limit(self) -> int | None:
        if self.dev_unlimited_llm_calls:
            return None
        return self.max_llm_calls_per_day

    def platform_list(self) -> list[str]:
        return [
            platform.strip()
            for platform in self.platforms.split(",")
            if platform.strip()
        ]
