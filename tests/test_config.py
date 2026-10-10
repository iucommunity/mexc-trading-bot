import pytest
from pydantic import SecretStr, ValidationError

from mexcbot.config import BotConfig, ConfigError, Mode, Secrets, load_config, validate_runtime


def no_env_secrets(**kwargs) -> Secrets:
    return Secrets(_env_file=None, **kwargs)


def test_example_config_loads():
    config = load_config("config.example.yaml")
    assert config.mode is Mode.PAPER
    assert config.symbols == ["BTC/USDT", "ETH/USDT"]


def test_defaults_to_paper_mode(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("symbols: [BTC/USDT]\n")
    assert load_config(path).mode is Mode.PAPER


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_rejects_invalid_values():
    with pytest.raises(ValidationError):
        BotConfig(poll_interval_sec=0)
    with pytest.raises(ValidationError):
        BotConfig(symbols=[])


def test_live_mode_requires_keys(monkeypatch):
    monkeypatch.delenv("MEXC_API_KEY", raising=False)
    monkeypatch.delenv("MEXC_API_SECRET", raising=False)
    with pytest.raises(ConfigError, match="live"):
        validate_runtime(BotConfig(mode=Mode.LIVE), no_env_secrets())


def test_live_mode_with_keys_ok():
    secrets = no_env_secrets(mexc_api_key=SecretStr("k"), mexc_api_secret=SecretStr("s"))
    validate_runtime(BotConfig(mode=Mode.LIVE), secrets)


def test_empty_keys_count_as_missing():
    secrets = no_env_secrets(mexc_api_key=SecretStr(""), mexc_api_secret=SecretStr(""))
    assert not secrets.has_exchange_keys
