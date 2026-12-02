from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path(".data")
    bus_backend: str = "kafka"
    kafka_bootstrap: str = "127.0.0.1:19092"
    kafka_engine_password: SecretStr = SecretStr("")
    kafka_portfolio_password: SecretStr = SecretStr("")
    kafka_allow_plaintext: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"
    qdrant_location: str = "http://127.0.0.1:6333"

    gemini_api_key: SecretStr = SecretStr("")
    google_project_number: str = ""
    google_application_credentials: str = ""
    gemini_rpm: int = Field(0, ge=0)
    gemini_tpm: int = Field(0, ge=0)
    gemini_rpd: int = Field(0, ge=0)
    gemini_max_output_tokens: int = Field(4096, ge=256, le=16384)
    cloud_fraction_pct: int = Field(5, ge=2, le=5)
    cloud_batch_seconds: int = Field(60, ge=1, le=900)
    review_enabled: bool = True

    llama_bin: str = "llama-completion"
    llama_model: Path = Path("models/qwen2.5-1.5b-instruct-q4_k_m.gguf")
    llama_gpu_layers: int = Field(0, ge=0, le=100)
    finbert_path: Path = Path("models/finbert")
    bge_path: Path = Path("models/bge-small-en-v1.5")

    cboe_vix_enabled: bool = True
    federal_register_enabled: bool = True
    sec_user_agent: str = ""
    sec_ciks: str = "0001849635,0000104169,0000936468,0000320193,0000034088,0000036104"
    oge_index_url: str = ""
    rss_urls: str = ""
    trusted_public_hosts: str = ""
    webhook_secret: SecretStr = SecretStr("")
    alpaca_api_key: SecretStr = SecretStr("")
    alpaca_api_secret: SecretStr = SecretStr("")
    portfolio_enabled: bool = True
    portfolio_strategy_version: str = Field("v02", pattern=r"^[a-zA-Z0-9_.-]{1,32}$")
    portfolio_mode: Literal["aggressive", "conservative"] = "aggressive"
    portfolio_feed: Literal["iex", "sip"] = "iex"
    portfolio_synthetic_enabled: bool = False
    portfolio_paper_enabled: bool = False
    portfolio_paper_key: SecretStr = SecretStr("")
    portfolio_paper_secret: SecretStr = SecretStr("")
    portfolio_control_token: SecretStr = SecretStr("")
    portfolio_max_quote_age_seconds: int = Field(5, gt=0, le=60)
    portfolio_max_event_age_seconds: int = Field(900, ge=30, le=7200)
    portfolio_intraday_leverage: Decimal = Field(Decimal(4), ge=1, le=4)
    portfolio_overnight_leverage: Decimal = Field(Decimal(2), ge=1, le=2)
    portfolio_leverage_enabled: bool = True
    portfolio_allow_shorts: bool = True
    portfolio_allow_fractional: bool = True
    portfolio_block_chase_risk: bool = True
    portfolio_close_assessment_minutes: int = Field(30, ge=1, le=120)
    portfolio_close_restrict_minutes: int = Field(15, ge=1, le=120)
    portfolio_close_reduce_minutes: int = Field(5, ge=1, le=120)
    portfolio_maintenance_buffer: Decimal = Field(Decimal(".05"), ge=0, le=1)
    portfolio_max_positions: int = Field(15, ge=1, le=100)
    portfolio_min_cash_fraction: Decimal = Field(Decimal(0), ge=0, le=1)
    portfolio_trailing_stop_fraction: Decimal = Field(Decimal(0), ge=0, lt=1)
    portfolio_benchmark_circuit_fraction: Decimal = Field(Decimal(0), ge=0, lt=1)
    portfolio_benchmark_window_seconds: int = Field(60, ge=10, le=300)
    portfolio_max_spread_fraction: Decimal = Field(Decimal(".015"), gt=0, lt=1)
    portfolio_symbol_initial_margin: dict[str, Decimal] = Field(default_factory=dict)
    portfolio_symbol_maintenance_margin: dict[str, Decimal] = Field(default_factory=dict)
    portfolio_symbol_limit: Decimal = Field(Decimal("0.50"), gt=0, le=10)
    portfolio_sector_limit: Decimal = Field(Decimal("0.80"), gt=0, le=10)
    portfolio_maintenance_ratio: Decimal = Field(Decimal("0.25"), gt=0, le=1)
    portfolio_drawdown_limit: Decimal = Field(Decimal("0.35"), ge=0, le=1)
    portfolio_risk_warning_drawdown: Decimal = Field(Decimal(".20"), gt=0, lt=1)
    portfolio_recovery_max_gross: Decimal = Field(Decimal(".25"), gt=0, le=1)
    portfolio_recovery_loss_limit: Decimal = Field(Decimal(".05"), gt=0, lt=1)
    portfolio_risk_approval_token: SecretStr = SecretStr("")
    portfolio_surprise_enabled: bool = False
    portfolio_surprise_exploration_enabled: bool = False
    portfolio_adaptive_fixed_enabled: bool = False
    portfolio_cash_cny_enabled: bool = False
    portfolio_daily_levered_spy_enabled: bool = False
    portfolio_max_order_quantity: Decimal = Field(Decimal(10000), gt=0, le=1000000)
    portfolio_base_size: Decimal = Field(Decimal("0.10"), gt=0, le=1)
    portfolio_slippage_bps: Decimal = Field(Decimal(2), ge=0, le=100)
    portfolio_commission_per_share: Decimal = Field(Decimal("0.005"), ge=0, le=10)
    portfolio_margin_apr: Decimal = Field(Decimal("0.08"), ge=0, le=1)
    portfolio_borrow_apr: Decimal = Field(Decimal("0.04"), ge=0, le=2)
    portfolio_intraday_financing: bool = True
    portfolio_margin_apr_tiers: dict[Decimal, Decimal] = Field(default_factory=dict)
    portfolio_symbol_borrow_apr: dict[str, Decimal] = Field(default_factory=dict)
    portfolio_execution_delay_ms: int = Field(400, ge=0, le=60000)
    portfolio_truth_enabled: bool = True
    portfolio_white_house_enabled: bool = True
    portfolio_truth_archive_enabled: bool = False
    portfolio_gdelt_query: str = ""
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    feishu_webhook: SecretStr = SecretStr("")
    feishu_webhook_secret: SecretStr = SecretStr("")

    @field_validator("bus_backend")
    @classmethod
    def valid_bus(cls, value: str) -> str:
        if value not in {"kafka", "sqlite"}:
            raise ValueError("Expected kafka or sqlite")
        return value

    def kafka_options(self, *, read_only: bool = False) -> dict:
        username = "alpha-portfolio" if read_only else "alpha-engine"
        password = self.kafka_portfolio_password if read_only else self.kafka_engine_password
        secret = password.get_secret_value()
        return {"username": username if secret else "", "password": secret,
                "allow_plaintext": self.kafka_allow_plaintext}

    @property
    def cloud_enabled(self) -> bool:
        return bool(self.gemini_api_key.get_secret_value() and self.google_project_number.isdecimal()
                    and min(self.gemini_rpm, self.gemini_tpm, self.gemini_rpd) > 0)
