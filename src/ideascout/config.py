from pathlib import Path

from pydantic import Field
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
    deepseek_model: str = "deepseek-chat"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_proxy: str = ""
    db_path: str = "data/ideascout.db"
    log_level: str = "INFO"
    daily_query_budget: int = Field(default=16, ge=0)
    platforms: str = "dy,wb,zhihu,tieba"
    analyze_comments: bool = True
    max_comment_signals_per_day: int = Field(default=100, ge=0)
    max_llm_calls_per_day: int = Field(default=DEFAULT_LLM_CALLS_PER_DAY, ge=0)
    digest_top_n: int = Field(default=8, ge=0)
    score_weights: str = ""
    retention_raw_days: int = Field(default=14, ge=1)
    retention_runs_days: int = Field(default=180, ge=1)
    retention_opportunities_days: int = Field(default=365, ge=1)
    vacuum_interval_days: int = Field(default=7, ge=0)
    db_size_warn_mb: int = Field(default=300, ge=0)

    def platform_list(self) -> list[str]:
        return [
            platform.strip()
            for platform in self.platforms.split(",")
            if platform.strip()
        ]
