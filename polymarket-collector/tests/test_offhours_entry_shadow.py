"""Closed-hours shadow of the 0.74 entry decision: log only, never trades."""

import logging
import time
from decimal import Decimal

from live.config import LiveConfig
from live.strategy import BtcGateDecision, StrategyPolicy
from live.strategy_runtime import LiveStrategyRuntime

CLOSED = {
    "allowed": False,
    "reason": "ENTRY_SCHEDULE_INACTIVE",
    "inactive_cause": "WEEKDAY_14_23",
}
OPEN = {"allowed": True, "reason": "ENTRY_SCHEDULE_ACTIVE"}


class FakeBtc:
    def __init__(self, decision, mode="enforce"):
        self.mode = mode
        self.decision = decision
        self.has_watches = False

    def evaluate(self, *, market, side, token_id):
        return {"decision": self.decision}

    def blocks(self, evaluation):
        return self.mode == "enforce" and not evaluation["decision"].allowed


def _runtime(*, schedule, btc=None, paused=False):
    runtime = LiveStrategyRuntime.__new__(LiveStrategyRuntime)
    runtime.policy = StrategyPolicy()
    runtime.config = LiveConfig(
        execution_mode="REAL_TRADING", continuous_trading_enabled=True
    )
    runtime.last_error = ""
    runtime._logger = logging.getLogger("live.strategy_runtime")
    runtime._entry_trigger_log_state = {}
    runtime._offhours_log_state = {}
    runtime._offhours_entered = {}
    runtime._btc = btc
    runtime.entry_schedule_status = lambda: dict(schedule)
    runtime._losing_cap_status_ram = lambda: {"allowed": True}
    runtime._entry_state_from_ram = lambda _event_id: {
        "paused": paused,
        "event_locked": False,
        "active_exposure": Decimal("0"),
        "canary_armed": False,
    }
    runtime._note_btc_shadow = lambda **_kwargs: None
    return runtime


def _event_id(remaining_seconds):
    # 5-minute window: the event id carries its start time.
    return f"btc-updown-5m-{int(time.time()) - 300 + remaining_seconds}"


def _frame(runtime, event_id, *, yes_ask="0.74", ready=True):
    market = {
        "event_id": event_id,
        "condition_id": "0xcondition",
        "yes_token_id": "yes-token",
        "no_token_id": "no-token",
    }
    runtime._market = lambda _condition_id: market
    return {
        "updates": [
            {"condition_id": "0xcondition", "asset_id": "yes-token",
             "outcome": "YES", "best_ask": yes_ask},
            {"condition_id": "0xcondition", "asset_id": "no-token",
             "outcome": "NO", "best_ask": "0.27"},
        ],
        "event_readiness": {
            "0xcondition": {"ready": ready, "reason": "READY" if ready else "BOOK_NOT_READY"}
        },
    }


def _offhours_lines(caplog):
    return [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("ENTRY_074_OFFHOURS")
    ]


PASS = BtcGateDecision(True, "BTC_GATE_PASS", Decimal("25"), Decimal("25"))
BELOW = BtcGateDecision(False, "BTC_DELTA_BELOW_MIN", Decimal("4"), Decimal("4"))


def test_closed_hours_logs_would_enter_and_still_blocks(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=CLOSED, btc=FakeBtc(PASS))
    event_id = _event_id(90)

    runtime._observe_entry_trigger(_frame(runtime, event_id))

    assert runtime.last_error == ""
    real = [m for m in (r.getMessage() for r in caplog.records)
            if m.startswith("ENTRY_074 event=")]
    assert real == [
        f"ENTRY_074 event={event_id} outcome=BLOCKED "
        "reason=ENTRY_SCHEDULE_INACTIVE side=YES readiness=READY"
    ]
    [line] = _offhours_lines(caplog)
    assert f"event={event_id} outcome=WOULD_ENTER reason=ENTRY_PRICE_EXACT side=YES" in line
    assert "btc=BTC_GATE_PASS btc_delta=25.00" in line
    assert "closed=WEEKDAY_14_23" in line


def test_closed_hours_btc_gate_blocks_the_shadow_entry(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=CLOSED, btc=FakeBtc(BELOW))

    runtime._observe_entry_trigger(_frame(runtime, _event_id(90)))

    [line] = _offhours_lines(caplog)
    assert "outcome=BLOCKED reason=BTC_DELTA_BELOW_MIN" in line
    assert "btc_delta=4.00" in line
    assert runtime._offhours_entered == {}


def test_one_shadow_entry_per_event(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=CLOSED, btc=FakeBtc(PASS))
    event_id = _event_id(90)

    runtime._observe_entry_trigger(_frame(runtime, event_id))
    runtime._observe_entry_trigger(_frame(runtime, event_id))

    lines = _offhours_lines(caplog)
    assert len(lines) == 2
    assert "outcome=WOULD_ENTER" in lines[0]
    assert "outcome=BLOCKED reason=EVENT_LOCKED" in lines[1]


def test_closed_hours_shadow_keeps_the_other_gates(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=CLOSED, btc=FakeBtc(PASS))
    runtime._observe_entry_trigger(_frame(runtime, _event_id(30)))
    runtime._observe_entry_trigger(_frame(runtime, _event_id(250)))
    runtime._observe_entry_trigger(_frame(runtime, _event_id(80), ready=False))
    paused = _runtime(schedule=CLOSED, btc=FakeBtc(PASS), paused=True)
    paused._observe_entry_trigger(_frame(paused, _event_id(90)))

    reasons = [line.split(" reason=")[1].split(" ")[0] for line in _offhours_lines(caplog)]
    assert reasons == [
        "ENTRY_FINAL_MINUTE", "BEFORE_ENTRY_WINDOW", "BOOK_NOT_READY", "PAUSE_ENTRIES",
    ]


def test_open_hours_write_no_shadow_line(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=OPEN, btc=FakeBtc(PASS))

    runtime._observe_entry_trigger(_frame(runtime, _event_id(90)))

    assert _offhours_lines(caplog) == []
    assert runtime._offhours_entered == {}


def test_no_074_ask_writes_nothing(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=CLOSED, btc=FakeBtc(PASS))

    runtime._observe_entry_trigger(_frame(runtime, _event_id(90), yes_ask="0.75"))

    assert _offhours_lines(caplog) == []


PROFIT_CAP = {"allowed": False, "reason": "DAILY_PROFIT_TARGET"}
LOSS_CAP = {"allowed": False, "reason": "DAILY_LOSING_TRADES_LIMIT"}


def test_profit_target_blocks_and_logs_the_shadow_entry(caplog):
    """2026-12-21: after the +$12 daily profit target the real entry is
    blocked and the shadow line says what it would have been."""
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=OPEN, btc=FakeBtc(PASS))
    runtime._losing_cap_status_ram = lambda: dict(PROFIT_CAP)
    event_id = _event_id(90)

    runtime._observe_entry_trigger(_frame(runtime, event_id))

    assert runtime.last_error == ""
    real = [m for m in (r.getMessage() for r in caplog.records)
            if m.startswith("ENTRY_074 event=")]
    assert real == [
        f"ENTRY_074 event={event_id} outcome=BLOCKED "
        "reason=DAILY_PROFIT_TARGET side=YES readiness=READY"
    ]
    [line] = _offhours_lines(caplog)
    assert "outcome=WOULD_ENTER reason=ENTRY_PRICE_EXACT side=YES" in line
    assert "closed=DAILY_PROFIT_TARGET" in line


def test_loss_cap_writes_no_shadow_line(caplog):
    caplog.set_level(logging.WARNING, logger="live.strategy_runtime")
    runtime = _runtime(schedule=OPEN, btc=FakeBtc(PASS))
    runtime._losing_cap_status_ram = lambda: dict(LOSS_CAP)

    runtime._observe_entry_trigger(_frame(runtime, _event_id(90)))

    assert _offhours_lines(caplog) == []
