"""Entry size is 13 shares (2026-12-15: 5 managed by STOP/TP + the rest held),
$12 spend cap: config default, hard validation and the daily-cap cost of one
losing trade agree."""

from decimal import Decimal

from live.config import LiveConfig
from live.strategy import AllInBudget, StrategyPolicy
from live.strategy_runtime import LOSING_TRADE_COST_USD


def test_default_token_cap_is_thirteen_and_others_are_rejected(monkeypatch):
    monkeypatch.delenv("LIVE_MAX_TRADE_TOKENS", raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_tokens == Decimal("13")
    assert not any("LIVE_MAX_TRADE_TOKENS" in e for e in config.validation_errors())
    for value in ("5", "10"):
        monkeypatch.setenv("LIVE_MAX_TRADE_TOKENS", value)
        errors = LiveConfig.from_env().validation_errors()
        assert "LIVE_MAX_TRADE_TOKENS must remain exactly 13" in errors


def test_spend_cap_is_twelve_dollars(monkeypatch):
    for key in ("LIVE_DEFAULT_TRADE_AMOUNT_USD", "LIVE_MAX_TRADE_AMOUNT_USD",
                "LIVE_MAX_TOTAL_EXPOSURE_USD"):
        monkeypatch.delenv(key, raising=False)
    config = LiveConfig.from_env()
    assert config.max_trade_amount_usd == config.default_trade_amount_usd == Decimal("12")
    assert config.max_total_exposure_usd == Decimal("12")
    assert not any("$12" in e or "EXPOSURE" in e for e in config.validation_errors())
    monkeypatch.setenv("LIVE_MAX_TRADE_AMOUNT_USD", "8")
    assert "entry amount and cap must remain exactly $12 All-In" in (
        LiveConfig.from_env().validation_errors()
    )
    # 13 shares at the 0.76 max price: $9.88 of notional, under the $12 cap
    assert AllInBudget().sdk_buy_parameters() == {"amount": "9.88", "max_spend": "12"}
    assert StrategyPolicy().max_shares == Decimal("13")


def test_split_defaults_on_with_five_managed(monkeypatch):
    monkeypatch.delenv("LIVE_SPLIT_EXIT_ENABLED", raising=False)
    monkeypatch.delenv("LIVE_SPLIT_MANAGED_SHARES", raising=False)
    config = LiveConfig.from_env()
    assert config.split_exit_enabled is True
    assert config.split_managed_shares == Decimal("5")
    assert config.safe_public_dict()["split_managed_shares"] == "5"
    monkeypatch.setenv("LIVE_SPLIT_EXIT_ENABLED", "0")  # kill switch
    assert LiveConfig.from_env().split_exit_enabled is False
    monkeypatch.setenv("LIVE_SPLIT_MANAGED_SHARES", "3")
    assert "LIVE_SPLIT_MANAGED_SHARES must remain exactly 5" in (
        LiveConfig.from_env().validation_errors()
    )


def test_losing_trade_cost_is_thirteen_shares_at_max_price():
    assert LOSING_TRADE_COST_USD == Decimal("13") * Decimal("0.76")
