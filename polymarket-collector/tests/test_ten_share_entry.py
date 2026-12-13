"""Entry size is 10 shares (2026-12-13, split 5 held + 5 managed): config
default, hard validation and the daily-cap cost of one losing trade agree."""

from decimal import Decimal

from live.config import LiveConfig
from live.strategy_runtime import LOSING_TRADE_COST_USD


def test_default_token_cap_is_ten_and_others_are_rejected(monkeypatch):
    monkeypatch.delenv("LIVE_MAX_TRADE_TOKENS", raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_tokens == Decimal("10")
    assert not any("LIVE_MAX_TRADE_TOKENS" in e for e in config.validation_errors())
    for value in ("5", "8"):
        monkeypatch.setenv("LIVE_MAX_TRADE_TOKENS", value)
        errors = LiveConfig.from_env().validation_errors()
        assert "LIVE_MAX_TRADE_TOKENS must remain exactly 10" in errors


def test_split_defaults_on_with_five_held(monkeypatch):
    monkeypatch.delenv("LIVE_SPLIT_EXIT_ENABLED", raising=False)
    monkeypatch.delenv("LIVE_SPLIT_HOLD_SHARES", raising=False)
    config = LiveConfig.from_env()
    assert config.split_exit_enabled is True
    assert config.split_hold_shares == Decimal("5")
    assert config.safe_public_dict()["split_exit_enabled"] is True
    monkeypatch.setenv("LIVE_SPLIT_EXIT_ENABLED", "0")  # kill switch
    assert LiveConfig.from_env().split_exit_enabled is False
    monkeypatch.setenv("LIVE_SPLIT_HOLD_SHARES", "3")
    assert "LIVE_SPLIT_HOLD_SHARES must remain exactly 5" in LiveConfig.from_env().validation_errors()


def test_losing_trade_cost_is_ten_shares_at_max_price():
    assert LOSING_TRADE_COST_USD == Decimal("10") * Decimal("0.76")
