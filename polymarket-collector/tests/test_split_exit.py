"""Split exits (2026-12-13): every entry buys 10 shares; 5 are held to
resolution, the other 5 are managed by the historical STOP 0.66 / EMERGENCY
0.60 / TP 0.96 exits. No invalid-entry liquidation. LIVE_SPLIT_EXIT_ENABLED=0
is the kill switch back to holding everything.
"""

import asyncio
from decimal import Decimal

from test_latched_market_exit import (
    RecordingSellAdapter,
    _book,
    _case,
    _exit_intents,
    _manage,
    _ok_reconcile,
)

SPLIT = {"hold_to_resolution": True, "split_exit_enabled": True}
HOLD_ONLY = {"hold_to_resolution": True, "split_exit_enabled": False}
TEN = Decimal("10")
FIVE = Decimal("5")


def _split_case(name, **kwargs):
    kwargs.setdefault("shares", TEN)
    kwargs.setdefault("minimum", FIVE)
    kwargs.setdefault("config_overrides", SPLIT)
    return _case(name, **kwargs)


def _supervise(runtime):
    async def tick():
        await runtime._refresh_hot_state_once()
        await runtime._drive_latched_exits_once()
    asyncio.run(tick())


def test_reserve_and_managed_shares():
    temp, _base, _repo, runtime, position = _split_case("split-reserve")
    try:
        assert runtime._split_hold_reserve(position) == FIVE
        assert runtime._split_managed_shares(position) == FIVE
        for acquired, managed in (("9.99", "0"), ("9", "0"), ("10", "5"), ("10.5", "5.5")):
            p = {**position, "acquired_shares_text": acquired, "remaining_shares_text": acquired}
            assert runtime._split_managed_shares(p) == Decimal(managed), acquired
        # after the managed slice is sold only the held 5 remain
        sold = {**position, "remaining_shares_text": "5"}
        assert runtime._split_managed_shares(sold) == 0
        # a partial stop fill leaves less than the minimum: it is held too
        partial = {**position, "remaining_shares_text": "7"}
        assert runtime._split_managed_shares(partial) == 0
    finally:
        temp.cleanup()


def test_stop_sells_only_the_managed_five_then_holds():
    temp, base, repo, runtime, position = _split_case("split-stop")
    try:
        _manage(runtime, _book(position["token_id"], "0.66", [("0.66", "10")]), "stop")
        intents = _exit_intents(base, position["position_id"])
        assert [i["purpose"] for i in intents] == ["STOP_066"]
        assert Decimal(intents[0]["requested_shares_text"]) == FIVE
        assert Decimal(intents[0]["filled_shares_text"]) == FIVE
        current = repo.position_for_token(position["token_id"])
        assert Decimal(current["remaining_shares_text"]) == FIVE

        _supervise(runtime)  # managed slice done -> back to plain hold
        current = repo.position_for_token(position["token_id"])
        assert current["state"] == "OPEN"
        assert current["stop_stage"] == 0
        assert Decimal(current["remaining_shares_text"]) == FIVE

        # the held 5 never get sold, however far the bid falls
        for label, bid in (("0.60", "0.60"), ("0.20", "0.20")):
            _manage(runtime, _book(position["token_id"], bid, [(bid, "10")]), label)
            _supervise(runtime)
        assert len(_exit_intents(base, position["position_id"])) == 1
        assert Decimal(repo.position_for_token(position["token_id"])["remaining_shares_text"]) == FIVE
    finally:
        temp.cleanup()


def test_bid_above_stop_does_nothing():
    temp, base, repo, runtime, position = _split_case("split-above")
    try:
        _manage(runtime, _book(position["token_id"], "0.67", [("0.67", "10")]), "above")
        assert _exit_intents(base, position["position_id"]) == []
        assert repo.position_for_token(position["token_id"])["stop_stage"] == 0
    finally:
        temp.cleanup()


def test_kill_switch_holds_everything():
    temp, base, repo, runtime, position = _split_case("split-off", config_overrides=HOLD_ONLY)
    try:
        for label, bid in (("0.66", "0.66"), ("0.20", "0.20")):
            _manage(runtime, _book(position["token_id"], bid, [(bid, "10")]), label)
        assert _exit_intents(base, position["position_id"]) == []
        current = repo.position_for_token(position["token_id"])
        assert current["state"] == "OPEN" and current["stop_stage"] == 0
        assert Decimal(current["remaining_shares_text"]) == TEN
    finally:
        temp.cleanup()


def test_partial_entry_fill_below_ten_is_held_entirely():
    temp, base, repo, runtime, position = _split_case("split-partial", shares=Decimal("9"))
    try:
        _manage(runtime, _book(position["token_id"], "0.50", [("0.50", "10")]), "crash")
        assert _exit_intents(base, position["position_id"]) == []
        assert repo.position_for_token(position["token_id"])["stop_stage"] == 0
        assert runtime._enqueue_stop_obligation(
            position, _book(position["token_id"], "0.50", [("0.50", "10")]),
            {"ready": True, "reason": "READY"}, frame_hash="partial",
        ) is False
    finally:
        temp.cleanup()


def test_take_profit_is_placed_for_the_managed_five_only():
    adapter = RecordingSellAdapter()
    temp, _base, repo, runtime, position = _split_case(
        "split-tp", paper=False, adapter=adapter, reconciliation=_ok_reconcile, sellable=TEN,
    )
    try:
        asyncio.run(runtime._ensure_take_profit(position))
        assert [c["purpose"] for c in adapter.create_calls] == ["TAKE_PROFIT"]
        assert Decimal(adapter.create_calls[0]["requested_size"]) == FIVE
        assert adapter.create_calls[0]["requested_price"] == "0.96"
        assert repo.position_for_token(position["token_id"]).get("tp_intent_id")
    finally:
        temp.cleanup()


def test_no_take_profit_when_nothing_is_managed():
    adapter = RecordingSellAdapter()
    temp, _base, _repo, runtime, position = _split_case(
        "split-tp-9", paper=False, adapter=adapter, reconciliation=_ok_reconcile,
        sellable=Decimal("9"), shares=Decimal("9"),
    )
    try:
        asyncio.run(runtime._ensure_take_profit(position))
        assert adapter.create_calls == []
    finally:
        temp.cleanup()


def test_filled_take_profit_returns_the_rest_to_hold():
    temp, base, repo, runtime, position = _split_case("split-tp-fill")
    try:
        intent = repo.reserve_position_intent(
            position, action="TP", purpose="TAKE_PROFIT", order_type="GTC",
            shares=FIVE, price_limit=Decimal("0.96"), book_hash="tp",
        )
        repo.apply_exit_fill(
            position_id=position["position_id"], intent_id=intent["intent_id"],
            sold_shares=FIVE, average_price=Decimal("0.96"), fees=Decimal("0"),
            final_state="FILLED", min_sellable=FIVE, purpose="TAKE_PROFIT",
            book_hash="tp-fill",
        )
        assert repo.position_for_token(position["token_id"])["state"] == "TP_OPEN"
        _supervise(runtime)
        current = repo.position_for_token(position["token_id"])
        assert current["state"] == "OPEN"
        assert Decimal(current["remaining_shares_text"]) == FIVE
        assert not current.get("tp_intent_id")
        # no new TP and no stop for the held 5
        _manage(runtime, _book(position["token_id"], "0.50", [("0.50", "10")]), "after-tp")
        assert _exit_intents(base, position["position_id"]) == []
    finally:
        temp.cleanup()


def test_live_stop_sell_request_is_five_shares():
    adapter = RecordingSellAdapter(response={
        "success": True, "status": "matched", "polymarket_order_id": "remote-stop",
    })
    temp, base, repo, runtime, position = _split_case(
        "split-live-stop", paper=False, adapter=adapter, reconciliation=_ok_reconcile,
        sellable=TEN,
    )
    try:
        _manage(runtime, _book(position["token_id"], "0.65", [("0.65", "10")]), "live-stop")
        sells = [c for c in adapter.create_calls if c["side"] == "SELL"]
        assert sells and all(Decimal(c["requested_size"]) == FIVE for c in sells)
        assert sells[0]["purpose"] == "STOP_066"
    finally:
        temp.cleanup()


def test_no_invalid_entry_liquidation_in_split_mode():
    temp, base, repo, runtime, position = _split_case("split-invalid")
    try:
        book = _book(position["token_id"], "0.70", [("0.70", "10")])
        runtime.set_exit_book_provider(lambda token_id: dict(book))
        cheap_fill = {**position, "average_entry_price_text": "0.60"}
        asyncio.run(runtime._evaluate_new_position_exit_state(cheap_fill))
        assert repo.position_for_token(position["token_id"])["stop_stage"] == 0
        assert _exit_intents(base, position["position_id"]) == []
    finally:
        temp.cleanup()


def test_new_position_already_below_stop_latches_the_managed_slice():
    temp, base, repo, runtime, position = _split_case("split-new-below")
    try:
        book = _book(position["token_id"], "0.60", [("0.60", "10")])
        runtime.set_exit_book_provider(lambda token_id: dict(book))
        asyncio.run(runtime._evaluate_new_position_exit_state(position))
        assert repo.position_for_token(position["token_id"])["stop_stage"] >= 1
        _supervise(runtime)
        intents = _exit_intents(base, position["position_id"])
        assert intents and all(Decimal(i["requested_shares_text"]) == FIVE for i in intents)
    finally:
        temp.cleanup()


def test_operator_emergency_close_still_sells_everything():
    temp, base, repo, runtime, position = _split_case("split-operator")
    try:
        book = _book(position["token_id"], "0.50", [("0.50", "10")])

        async def close():
            await runtime._refresh_hot_state_once()
            fresh = runtime._position_by_id_from_ram(position["position_id"])
            await runtime._market_exit_fak(
                fresh, book, purpose="EMERGENCY_OPERATOR",
                min_price=Decimal("0.01"), frame_hash="operator",
            )
        asyncio.run(close())
        assert Decimal(repo.position_for_token(position["token_id"])["remaining_shares_text"]) == 0
    finally:
        temp.cleanup()


def test_status_reports_split_mode():
    temp, _base, _repo, runtime, _position = _split_case("split-status")
    try:
        assert runtime._split_exits() is True
        assert runtime.health()["hold_to_resolution"] is True
    finally:
        temp.cleanup()


def test_v2_stop_sell_of_five_reaches_the_exchange():
    from test_order_attempt_logging import environment, stop_order
    from test_protocol_v2_support import V2_YES, RecordingClient

    client = RecordingClient()
    temporary, _base, _strategy, adapter = environment(client)
    try:
        result = asyncio.run(adapter.create_order(stop_order(
            token_id=V2_YES, order_type="FAK", requested_size="5", min_price="0.01",
        )))
        assert result.get("failure_reason") is None, result
        assert client.post_calls == 1
        assert client.balance_calls[0]["asset_type"] == "CONDITIONAL-V2"
    finally:
        temporary.cleanup()
