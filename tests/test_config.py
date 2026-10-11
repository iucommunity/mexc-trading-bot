from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from mexcbot.config import BotConfig, ConfigError, Mode, Secrets, load_config, validate_runtime

PAIRS = {"BTC/USDT": {"weight": 50}, "ETH/USDT": {"weight": 50}}


def make_config(**kwargs) -> BotConfig:
    return BotConfig.model_validate({"capital_usdt": 1000, "pairs": PAIRS, **kwargs})


def no_env_secrets(**kwargs) -> Secrets:
    return Secrets(_env_file=None, **kwargs)


def test_example_config_loads():
    config = load_config("config.example.yaml")
    assert config.mode is Mode.PAPER
    assert config.symbols == ["BTC/USDT", "ETH/USDT"]
    assert config.grid.spacing_pct == Decimal("1.0")


def test_defaults_to_paper_mode(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("capital_usdt: 500\npairs:\n  BTC/USDT: {weight: 1}\n")
    assert load_config(path).mode is Mode.PAPER


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_rejects_invalid_values():
    with pytest.raises(ValidationError):
        make_config(poll_interval_sec=0)
    with pytest.raises(ValidationError):
        make_config(pairs={})
    with pytest.raises(ValidationError, match="USDT"):
        make_config(pairs={"BTC/ETH": {"weight": 1}})
    with pytest.raises(ValidationError):
        make_config(grid={"spacing_pct": 1, "typo_field": 2})


def test_budget_split_respects_reserve_and_weights():
    config = make_config(reserve_pct=20, pairs={"BTC/USDT": {"weight": 60}, "ETH/USDT": {"weight": 40}})
    assert config.budget_for("BTC/USDT") == Decimal("480")
    assert config.budget_for("ETH/USDT") == Decimal("320")


def test_per_pair_grid_override_merges_deeply():
    config = make_config(
        pairs={"BTC/USDT": {"weight": 1}, "ETH/USDT": {"weight": 1, "grid": {"range": {"atr_multiplier": 4}}}}
    )
    eth = config.grid_for("ETH/USDT")
    assert eth.range.atr_multiplier == 4
    assert eth.range.atr_period == config.grid.range.atr_period  # untouched sibling kept
    assert config.grid_for("BTC/USDT").range.atr_multiplier == 3


def test_invalid_per_pair_override_fails_at_load():
    with pytest.raises(ValidationError):
        make_config(pairs={"BTC/USDT": {"weight": 1, "grid": {"spacing_pct": -1}}})


def test_live_mode_requires_keys(monkeypatch):
    monkeypatch.delenv("MEXC_API_KEY", raising=False)
    monkeypatch.delenv("MEXC_API_SECRET", raising=False)
    with pytest.raises(ConfigError, match="live"):
        validate_runtime(make_config(mode="live"), no_env_secrets())


def test_live_mode_with_keys_ok():
    secrets = no_env_secrets(mexc_api_key=SecretStr("k"), mexc_api_secret=SecretStr("s"))
    validate_runtime(make_config(mode="live"), secrets)


def test_empty_keys_count_as_missing():
    secrets = no_env_secrets(mexc_api_key=SecretStr(""), mexc_api_secret=SecretStr(""))
    assert not secrets.has_exchange_keys


def test_fixed_budget_pairs_and_growth_capital():
    config = BotConfig.model_validate({
        "capital_usdt": 1000,
        "pairs": {"BTC/USDT": {"weight": 50}, "ETH/USDT": {"weight": 50},
                  "ENA/USDT": {"budget_usdt": 500, "adopt_coins": 8554.86, "short": {"size": 0.25, "stop_pct": 15}}},
        "short": {"enabled": True},
    })
    assert config.budget_for("ENA/USDT") == 500
    assert config.budget_for("BTC/USDT") == config.budget_for("ETH/USDT") == 250
    assert config.growth_capital == 500  # only the weighted pairs grow
    ena = config.short_for("ENA/USDT")
    assert ena.enabled and ena.size == Decimal("0.25") and ena.stop_pct == 15
    assert config.short_for("BTC/USDT").size == Decimal("0.5") and config.short_for("BTC/USDT").stop_pct is None


def test_pair_sizing_is_validated():
    with pytest.raises(ValidationError, match="exactly one"):
        make_config(pairs={"BTC/USDT": {"weight": 1, "budget_usdt": 100}})
    with pytest.raises(ValidationError, match="exactly one"):
        make_config(pairs={"BTC/USDT": {}})
    with pytest.raises(ValidationError, match="exceed"):
        make_config(pairs={"BTC/USDT": {"budget_usdt": 2000}})
    with pytest.raises(ValidationError, match="no capital left"):
        make_config(pairs={"BTC/USDT": {"budget_usdt": 1000}, "ETH/USDT": {"weight": 1}})
