"""Configuration: bot settings from YAML, secrets from environment / .env."""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Mode(str, Enum):
    PAPER = "paper"  # live market data, simulated orders
    LIVE = "live"  # real orders with real funds


class RangeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # atr:   price +/- atr_multiplier x daily ATR, clamped to [min_pct, max_pct]
    # fixed: from price - down_pct% to price + up_pct% (e.g. a deep accumulation range)
    mode: Literal["atr", "fixed"] = "atr"
    down_pct: Decimal = Field(default=Decimal(30), gt=0, lt=100)
    up_pct: Decimal = Field(default=Decimal(10), gt=0)
    atr_period: int = Field(default=14, ge=2)  # daily candles
    atr_multiplier: Decimal = Field(default=Decimal(3), gt=0)  # half-width = multiplier x ATR
    min_pct: Decimal = Field(default=Decimal(5), gt=0)
    max_pct: Decimal = Field(default=Decimal(25), gt=0, lt=100)

    @model_validator(mode="after")
    def _check_bounds(self) -> RangeSettings:
        if self.min_pct > self.max_pct:
            raise ValueError("range.min_pct must be <= range.max_pct")
        return self


class TrendSettings(BaseModel):
    """Only run the grid while price is above its N-day average."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    sma_days: int = Field(default=50, ge=2)
    # Hysteresis: the trend turns up above SMA x (1 + band) and down below SMA x (1 - band),
    # so price hovering around the average doesn't flip the grid on and off.
    band_pct: Decimal = Field(default=Decimal(0), ge=0, lt=50)
    # What to do when the trend turns down while the grid is running:
    #   ignore     - keep trading (the filter only gates starts and restarts)
    #   pause_buys - cancel resting buys, keep sells; rebuild when the trend recovers
    #   exit       - cancel everything and sell to USDT; restart when the trend recovers
    on_downtrend: Literal["ignore", "pause_buys", "exit"] = "pause_buys"
    # Crash guard: act at once (instead of at the next daily close) when the live price falls
    # this % below the average; then wait for a daily close back above it. None = off.
    crash_exit_pct: Decimal | None = Field(default=None, gt=0, lt=50)


class GridSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spacing_pct: Decimal = Field(default=Decimal(1), gt=0, le=20)
    range: RangeSettings = Field(default_factory=RangeSettings)
    # Sell everything if price falls this far below the grid's lower bound (null = never:
    # hold the coins and wait for price to come back).
    stop_loss_pct: Decimal | None = Field(default=Decimal(5), gt=0, lt=100)
    # Rebuild the grid around the new price when price breaks above the upper bound.
    trail_up: bool = True
    # After a stop-loss, rebuild automatically after this many hours (null = stay stopped).
    restart_after_stop_hours: float | None = Field(default=None, gt=0)
    trend: TrendSettings = Field(default_factory=TrendSettings)


class ShortSettings(BaseModel):
    """Short side: while a coin's grid waits in USDT (downtrend), short its USDT perpetual."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Short notional as a share of the coin's grid equity (0.5 = half). Isolated margin.
    size: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)
    leverage: int = Field(default=1, ge=1, le=2)
    # Close the short at once if price rises this % above its entry (null = only the daily
    # trend rule closes it); no new short until the grid's next waiting period.
    stop_pct: Decimal | None = Field(default=None, gt=0, lt=100)


class TelegramSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True  # needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env
    daily_summary_utc_hour: int = Field(default=7, ge=0, le=23)
    # Warn once when the bot's value falls this % below the money put in (alerts only, no trading).
    loss_alert_pcts: list[Decimal] = Field(default_factory=lambda: [Decimal(10), Decimal(20)])


class CapitalPlan(BaseModel):
    """Target split of the bot's value across pairs, used by the weekly review to propose
    capital steps. Phase 1: grow only the weighted pairs until no fixed-budget pair is above
    its target. Phase 2: grow all pairs together in the target proportions."""

    model_config = ConfigDict(extra="forbid")

    target_split: dict[str, Decimal] = Field(default_factory=dict)  # e.g. {ENA/USDT: 40, BTC/USDT: 30}
    step_days: int = Field(default=7, ge=1)  # minimum days at a capital level before the next step
    buffer_usdt: Decimal = Field(default=Decimal(0), ge=0)  # USDT always kept outside the bot
    # Automatic steps: the bot takes the plan's step itself (checked after each daily summary)
    # once every check passes - no approval needed. Off by default.
    auto: bool = False
    max_share_pct: Decimal | None = Field(default=None, gt=0, le=100)  # bot at most this % of trading money
    min_running_days: Decimal = Field(default=Decimal(3), ge=0)  # grid trading at least this long first
    max_loss_pct: Decimal = Field(default=Decimal(10), gt=0)  # no step while the bot is this % below the money in


class PairConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Either a share of the capital (weight) or a fixed USDT budget. Pairs with a fixed budget
    # don't grow when capital_usdt is raised; weighted pairs share whatever is left.
    weight: Decimal | None = Field(default=None, gt=0)
    budget_usdt: Decimal | None = Field(default=None, gt=0)
    # Coins you already hold that this pair's grid takes over once, at its first start
    # (on top of its USDT budget). From then on the bot manages - and may sell - them.
    adopt_coins: Decimal | None = Field(default=None, gt=0)
    grid: dict[str, Any] = Field(default_factory=dict)  # overrides of the global grid settings
    short: dict[str, Any] = Field(default_factory=dict)  # overrides of the global short settings

    @model_validator(mode="after")
    def _one_sizing(self) -> PairConfig:
        if (self.weight is None) == (self.budget_usdt is None):
            raise ValueError("each pair needs exactly one of weight or budget_usdt")
        return self


def _deep_merge(base: dict, overrides: dict) -> dict:
    merged = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


class BotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode = Mode.PAPER
    # Total USDT the bot may use - not necessarily your whole account balance.
    capital_usdt: Decimal = Field(gt=0)
    # Percentage of capital kept as untouched USDT. The grids never draw on it, so it only
    # lowers how much is invested; keep spare USDT outside the bot instead (default 0).
    reserve_pct: Decimal = Field(default=Decimal(0), ge=0, lt=100)
    grid: GridSettings = Field(default_factory=GridSettings)
    pairs: dict[str, PairConfig] = Field(min_length=1)
    poll_interval_sec: float = Field(default=5.0, gt=0)
    status_interval_min: float = Field(default=60.0, gt=0)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    short: ShortSettings = Field(default_factory=ShortSettings)
    capital_plan: CapitalPlan = Field(default_factory=CapitalPlan)
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs")
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check_pairs(self) -> BotConfig:
        for symbol in self.pairs:
            if not symbol.endswith("/USDT"):
                raise ValueError(f"{symbol}: only */USDT pairs are supported (capital is in USDT)")
            self.grid_for(symbol)  # validate per-pair overrides early
            self.short_for(symbol)
        for symbol, share in self.capital_plan.target_split.items():
            if symbol not in self.pairs or share <= 0:
                raise ValueError(f"capital_plan.target_split: {symbol} must be a configured pair with a share > 0")
        fixed = sum((p.budget_usdt for p in self.pairs.values() if p.budget_usdt), Decimal(0))
        if fixed > self.tradable:
            raise ValueError(f"fixed budgets ({fixed}) exceed the tradable capital ({self.tradable})")
        if fixed == self.tradable and any(p.weight for p in self.pairs.values()):
            raise ValueError("no capital left for the weighted pairs - raise capital_usdt")
        return self

    @property
    def symbols(self) -> list[str]:
        return list(self.pairs)

    def grid_for(self, symbol: str) -> GridSettings:
        overrides = self.pairs[symbol].grid
        if not overrides:
            return self.grid
        return GridSettings.model_validate(_deep_merge(self.grid.model_dump(), overrides))

    def short_for(self, symbol: str) -> ShortSettings:
        overrides = self.pairs[symbol].short
        if not overrides:
            return self.short
        return ShortSettings.model_validate(_deep_merge(self.short.model_dump(), overrides))

    @property
    def tradable(self) -> Decimal:
        return self.capital_usdt * (1 - self.reserve_pct / 100)

    def budget_for(self, symbol: str) -> Decimal:
        pair = self.pairs[symbol]
        if pair.budget_usdt is not None:
            return pair.budget_usdt
        fixed = sum((p.budget_usdt for p in self.pairs.values() if p.budget_usdt), Decimal(0))
        total_weight = sum(p.weight for p in self.pairs.values() if p.weight)
        return (self.tradable - fixed) * pair.weight / total_weight

    @property
    def growth_capital(self) -> Decimal:
        """USDT in the weighted pairs - the part that grows when capital_usdt is raised."""
        return sum((self.budget_for(s) for s, p in self.pairs.items() if p.weight), Decimal(0))


class Secrets(BaseSettings):
    """Loaded from environment variables, falling back to a .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    mexc_api_key: SecretStr | None = None
    mexc_api_secret: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    @property
    def has_telegram(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_bot_token.get_secret_value() and self.telegram_chat_id)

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
