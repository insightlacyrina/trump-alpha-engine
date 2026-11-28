from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path(".data")
    bus_backend: str = "kafka"
    kafka_bootstrap: str = "127.0.0.1:19092"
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

    @property
    def cloud_enabled(self) -> bool:
        return bool(self.gemini_api_key.get_secret_value() and self.google_project_number.isdecimal()
                    and min(self.gemini_rpm, self.gemini_tpm, self.gemini_rpd) > 0)
