"""The bot's own entry, while it is being sent, must not pause entries.

2026-12-07: the 0.5 s pause-recovery tick saw the entry intent the bot had
just reserved (RESERVED/SUBMITTING, no remote id yet), counted it as an
UNRESOLVED_INTENT, paused entries as RECONCILIATION_GAP, and the pre-post
guard then refused that same order (two winning entries lost that day).
"""

from datetime import datetime, timedelta, timezone

from live.strategy_repository import StrategyRepository

from tests.test_pause_recovery import build_clean

EVENT = "btc-updown-5m-1796639400"


def _reserve(strategy):
    event = strategy.reserve_event_entry(
        event_id=EVENT,
        condition_id="0xcondition",
        token_id="yes-token",
        side="YES",
        simultaneous=False,
        reason_code="ENTRY_PRICE_EXACT",
    )
    return str(event["entry_intent_id"])


def _blockers(recovery):
    return {blocker.code for blocker in recovery.evaluate_entry_release_gates().blockers}


def test_own_in_flight_submission_does_not_pause_entries():
    temp, _base, strategy, _market, _user, recovery = build_clean()
    try:
        intent_id = _reserve(strategy)
        assert not _blockers(recovery) & {
            "UNRESOLVED_INTENT", "UNKNOWN_ORDER_FILL_OR_CANCELLATION",
        }
        strategy.update_intent(intent_id, state="SUBMITTING")

        result = recovery.tick()

        assert not strategy.pause_entries()
        assert "UNRESOLVED_INTENT" not in result.blockers
        evidence = recovery.evaluate_entry_release_gates().evidence
        assert evidence["submissions_in_flight"] == [intent_id]
    finally:
        temp.cleanup()


def test_intent_reserved_by_another_process_still_pauses():
    # After a restart the in-memory set is empty: the intent is unknown.
    temp, base, strategy, _market, _user, recovery = build_clean()
    try:
        _reserve(StrategyRepository(base))

        recovery.tick()

        assert strategy.pause_entries()
        assert strategy.pause_record()["pause_cause"] == "RECONCILIATION_GAP"
    finally:
        temp.cleanup()


def test_submission_older_than_grace_still_pauses():
    temp, base, strategy, _market, _user, recovery = build_clean()
    try:
        intent_id = _reserve(strategy)
        old = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
        with base.connect() as conn:
            conn.execute(
                "UPDATE live_strategy_intents SET created_at=? WHERE intent_id=?",
                (old, intent_id),
            )
            conn.commit()

        recovery.tick()

        assert strategy.pause_entries()
        assert "UNRESOLVED_INTENT" in _blockers(recovery)
    finally:
        temp.cleanup()


def test_unknown_submission_result_still_pauses():
    temp, _base, strategy, _market, _user, recovery = build_clean()
    try:
        intent_id = _reserve(strategy)
        strategy.update_intent(intent_id, state="RECONCILIATION_REQUIRED")

        recovery.tick()

        assert strategy.pause_entries()
        assert {"UNRESOLVED_INTENT", "UNKNOWN_ORDER_FILL_OR_CANCELLATION"} <= _blockers(recovery)
    finally:
        temp.cleanup()


def test_resting_order_with_remote_id_still_pauses():
    temp, _base, strategy, _market, _user, recovery = build_clean()
    try:
        intent_id = _reserve(strategy)
        strategy.update_intent(
            intent_id, state="SUBMITTED", remote_order_id="0xorder",
        )

        recovery.tick()

        assert strategy.pause_entries()
        assert "UNRESOLVED_INTENT" in _blockers(recovery)
    finally:
        temp.cleanup()


def test_finished_submission_leaves_nothing_behind():
    temp, _base, strategy, _market, _user, recovery = build_clean()
    try:
        intent_id = _reserve(strategy)
        strategy.update_intent(intent_id, state="ZERO_FILL", final_at="2026-12-07T10:33:09+00:00")

        recovery.tick()

        assert not strategy.pause_entries()
        assert not strategy.intent_submission_inflight(intent_id)
    finally:
        temp.cleanup()
