"""Entry size is 5 shares (2026-12-10): config default, hard validation, and
the order the live runtime sends all agree on 5."""

from decimal import Decimal

from live.config import LiveConfig
from live.strategy_runtime import LOSING_TRADE_COST_USD


def test_default_token_cap_is_five_and_eight_is_rejected(monkeypatch):
    monkeypatch.delenv("LIVE_MAX_TRADE_TOKENS", raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_tokens == Decimal("5")
    assert not any("LIVE_MAX_TRADE_TOKENS" in e for e in config.validation_errors())

    monkeypatch.setenv("LIVE_MAX_TRADE_TOKENS", "8")
    errors = LiveConfig.from_env().validation_errors()
    assert "LIVE_MAX_TRADE_TOKENS must remain exactly 5" in errors


def test_losing_trade_cost_is_five_shares_at_max_price():
    assert LOSING_TRADE_COST_USD == Decimal("5") * Decimal("0.76")
