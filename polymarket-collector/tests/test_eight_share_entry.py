"""Entry size is 8 shares, $8 spend cap, every share held to resolution
(2026-12-20: no STOP / TP; the split exits are off by default). Config
default, hard validation and the daily-cap cost of one losing trade agree."""

from decimal import Decimal

from live.config import LiveConfig
from live.strategy import AllInBudget, StrategyPolicy
from live.strategy_runtime import LOSING_TRADE_COST_USD


def test_default_token_cap_is_eight_and_others_are_rejected(monkeypatch):
    monkeypatch.delenv("LIVE_MAX_TRADE_TOKENS", raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_tokens == Decimal("8")
    assert not any("LIVE_MAX_TRADE_TOKENS" in e for e in config.validation_errors())
    for value in ("5", "10", "13"):
        monkeypatch.setenv("LIVE_MAX_TRADE_TOKENS", value)
        errors = LiveConfig.from_env().validation_errors()
        assert "LIVE_MAX_TRADE_TOKENS must remain exactly 8" in errors


def test_spend_cap_is_eight_dollars(monkeypatch):
    for key in ("LIVE_DEFAULT_TRADE_AMOUNT_USD", "LIVE_MAX_TRADE_AMOUNT_USD",
                "LIVE_MAX_TOTAL_EXPOSURE_USD"):
        monkeypatch.delenv(key, raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_amount_usd == config.default_trade_amount_usd == Decimal("8")
    assert config.max_total_exposure_usd == Decimal("8")
    assert not any("$8" in e or "EXPOSURE" in e for e in config.validation_errors())
    monkeypatch.setenv("LIVE_MAX_TRADE_AMOUNT_USD", "12")
    assert "entry amount and cap must remain exactly $8 All-In" in (
        LiveConfig.from_env().validation_errors()
    )
    # 8 shares at the 0.76 max price: $6.08 of notional, under the $8 cap
    assert AllInBudget().sdk_buy_parameters() == {"amount": "6.08", "max_spend": "8"}
    assert StrategyPolicy().max_shares == Decimal("8")


def test_hold_everything_by_default_split_is_opt_in(monkeypatch):
    monkeypatch.delenv("LIVE_SPLIT_EXIT_ENABLED", raising=False)
    monkeypatch.delenv("LIVE_HOLD_TO_RESOLUTION", raising=False)
    config = LiveConfig.from_env()
    assert config.hold_to_resolution is True
    assert config.split_exit_enabled is False
    assert config.safe_public_dict()["split_exit_enabled"] is False
    monkeypatch.setenv("LIVE_SPLIT_EXIT_ENABLED", "1")  # explicit opt-in only
    assert LiveConfig.from_env().split_exit_enabled is True


def test_losing_trade_cost_is_eight_shares_at_max_price():
    assert LOSING_TRADE_COST_USD == Decimal("8") * Decimal("0.76")
