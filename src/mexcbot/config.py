"""Configuration: bot settings from YAML, secrets from environment / .env."""

from __future__ import annotations

from enum import Enum
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Mode(str, Enum):
    PAPER = "paper"  # live market data, simulated orders
    LIVE = "live"  # real orders with real funds


class BotConfig(BaseModel):
    mode: Mode = Mode.PAPER
    symbols: list[str] = Field(default_factory=lambda: ["BTC/USDT", "ETH/USDT"], min_length=1)
    poll_interval_sec: float = Field(default=5.0, gt=0)
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs")
    log_level: str = "INFO"


class Secrets(BaseSettings):
    """Loaded from environment variables, falling back to a .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    mexc_api_key: SecretStr | None = None
    mexc_api_secret: SecretStr | None = None

    @property
    def has_exchange_keys(self) -> bool:
        return bool(
            self.mexc_api_key
            and self.mexc_api_secret
            and self.mexc_api_key.get_secret_value()
            and self.mexc_api_secret.get_secret_value()
        )


class ConfigError(Exception):
    pass


def load_config(path: str | Path) -> BotConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path} (copy config.example.yaml to {path.name})")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")
    return BotConfig.model_validate(raw)


def validate_runtime(config: BotConfig, secrets: Secrets) -> None:
    """Fail fast on combinations that must never start."""
    if config.mode is Mode.LIVE and not secrets.has_exchange_keys:
        raise ConfigError("mode is 'live' but MEXC_API_KEY / MEXC_API_SECRET are not set")
