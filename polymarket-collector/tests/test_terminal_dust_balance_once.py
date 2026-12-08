"""Closed losing DUST is read from the balance endpoint once, not every pass.

Live had 223 closed losing DUST rows from old markets. Every reconciliation
pass (~30 s) asked the CLOB balance endpoint about each of them, the CLOB
answered 429, and every 429 paused entries (~5 h of pauses in one day).
"""
import asyncio

from live.reconciliation import ReconciliationWorker
from tests.test_live_full_strategy import _resolved_position_case


def _make_closed_dust(base, position, *, sellable="0"):
    with base.connect() as conn:
        conn.execute(
            """
            UPDATE live_strategy_positions
            SET state='DUST',
                remaining_shares_text='0.006664',
                sellable_shares_text=?,
                dust_shares_text='0.006664',
                closed_at='2026-08-01T00:00:00+00:00'
            WHERE position_id=?
            """,
            (sellable, position["position_id"]),
        )
        conn.commit()


def _run(worker):
    worker._rate_limit_retry_after = 0
    return asyncio.run(worker.run_once("test"))


def test_closed_losing_dust_balance_is_read_once_per_process():
    temp, base, strategy, adapter, position = _resolved_position_case(
        event_id="terminal-dust-once", winner_is_local=False, balance="0.006664",
    )
    try:
        _make_closed_dust(base, position)
        worker = ReconciliationWorker(base, adapter, strategy)
        token = position["token_id"]
        for _ in range(3):
            result = _run(worker)
            assert result["status"] == "ok", result
        assert adapter.balance_calls.get(token) == 1
        current = strategy.position_for_token(token)
        assert current["state"] == "DUST" and current["closed_at"]
    finally:
        temp.cleanup()


def test_a_new_process_verifies_the_dust_again():
    temp, base, strategy, adapter, position = _resolved_position_case(
        event_id="terminal-dust-restart", winner_is_local=False, balance="0.006664",
    )
    try:
        _make_closed_dust(base, position)
        _run(ReconciliationWorker(base, adapter, strategy))
        _run(ReconciliationWorker(base, adapter, strategy))
        assert adapter.balance_calls.get(position["token_id"]) == 2
    finally:
        temp.cleanup()


def test_dust_that_changes_is_checked_again():
    temp, base, strategy, adapter, position = _resolved_position_case(
        event_id="terminal-dust-changed", winner_is_local=False, balance="0.006664",
    )
    try:
        _make_closed_dust(base, position)
        worker = ReconciliationWorker(base, adapter, strategy)
        _run(worker)
        token = position["token_id"]
        assert adapter.balance_calls.get(token) == 1
        # Something reopened the row: it must go back through the full check.
        with base.connect() as conn:
            conn.execute(
                "UPDATE live_strategy_positions SET closed_at=NULL "
                "WHERE position_id=?",
                (position["position_id"],),
            )
            conn.commit()
        _run(worker)
        assert adapter.balance_calls.get(token) > 1
        assert position["position_id"] not in worker._terminal_dust_confirmed
    finally:
        temp.cleanup()


def test_dust_above_min_order_is_never_cached():
    # A loser balance at/above min_order is not terminal dust, so it keeps
    # getting the authoritative read every pass exactly as before.
    temp, base, strategy, adapter, position = _resolved_position_case(
        event_id="terminal-dust-large", winner_is_local=False, balance="6",
    )
    try:
        _make_closed_dust(base, position)
        worker = ReconciliationWorker(base, adapter, strategy)
        _run(worker)
        after_first = adapter.balance_calls.get(position["token_id"])
        second = _run(worker)
        assert adapter.balance_calls.get(position["token_id"]) > after_first
        assert not worker._terminal_dust_confirmed
        assert second["status"] == "gaps"
    finally:
        temp.cleanup()


def test_winning_dust_is_never_cached():
    temp, base, strategy, adapter, position = _resolved_position_case(
        event_id="terminal-dust-winner", winner_is_local=True, balance="0.006664",
    )
    try:
        _make_closed_dust(base, position)
        worker = ReconciliationWorker(base, adapter, strategy)
        _run(worker)
        # The winner leaves DUST for the redemption path; it is never cached.
        assert not worker._terminal_dust_confirmed
        assert strategy.position_for_token(position["token_id"])[
            "state"
        ] == "REDEEM_PENDING"
    finally:
        temp.cleanup()
