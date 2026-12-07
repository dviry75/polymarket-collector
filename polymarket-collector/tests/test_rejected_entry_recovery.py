from decimal import Decimal

import pytest

from live.order_attempts import OrderAttemptRecorder
from live.repository import LiveRepository, now_iso
from live.strategy_repository import StrategyRepository


class RequestRejectedError(Exception):
    """Same class name the SDK raises for a non-success HTTP status."""


class TransportError(Exception):
    pass


def _rejected_entry(tmp_path, *, exception=None, remote_order_id=None):
    base = LiveRepository(tmp_path / "rejected.sqlite3")
    base.migrate(True)
    repo = StrategyRepository(base)
    repo.migrate(pause_entries_default=False)
    event_id = "btc-updown-5m-1796595600"
    event = repo.reserve_event_entry(
        event_id=event_id,
        condition_id="0xcondition",
        token_id="yes-token",
        side="YES",
        simultaneous=False,
        reason_code="ENTRY_074",
    )
    intent_id = str(event["entry_intent_id"])
    repo.update_intent(
        intent_id,
        state="RECONCILIATION_REQUIRED",
        submitted_at=now_iso(),
        remote_order_id=remote_order_id,
        reason_code="REQUESTREJECTEDERROR: INVALID POLY_1271 SIGNATURE",
    )
    recorder = OrderAttemptRecorder(base)
    attempt = recorder.start(
        "CREATE_ORDER",
        {
            "intent_id": intent_id,
            "event_id": event_id,
            "condition_id": "0xcondition",
            "token_id": "yes-token",
            "purpose": "ENTRY",
            "side": "BUY",
            "order_type": "FAK",
        },
    )
    error = exception or RequestRejectedError(
        "invalid POLY_1271 signature: signature does not match order hash"
    )
    recorder.result(
        attempt,
        result_status="UNKNOWN",
        success=False,
        exception=error,
        error_code=f"{type(error).__name__}: {error}",
    )
    return base, repo, intent_id, event_id


def _resolve(repo, intent_id, **overrides):
    kwargs = {
        "authoritative_balance": Decimal("0"),
        "identity_verified": True,
        "matching_open_orders": 0,
        "matching_trades": 0,
    }
    kwargs.update(overrides)
    return repo.resolve_rejected_entry_without_remote_id(intent_id, **kwargs)


def test_rejected_entry_closes_as_zero_fill(tmp_path):
    base, repo, intent_id, event_id = _rejected_entry(tmp_path)

    result = _resolve(repo, intent_id)

    assert result["after"]["intent_state"] == "ZERO_FILL"
    intent = repo.intent(intent_id)
    assert intent["state"] == "ZERO_FILL"
    assert intent["reason_code"] == "OPERATOR_VERIFIED_REJECTED_ENTRY"
    assert intent["final_at"]
    with base.connect() as conn:
        event_status = conn.execute(
            "SELECT status FROM live_event_states WHERE event_id=?", (event_id,)
        ).fetchone()[0]
        deals = conn.execute(
            "SELECT state,final_reason FROM live_strategy_deals "
            "WHERE entry_intent_id=?",
            (intent_id,),
        ).fetchall()
        audit = conn.execute(
            "SELECT status,reason FROM live_audit_log "
            "WHERE action='resolve_rejected_entry' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert event_status == "ENTRY_ZERO_FILL"
    assert [tuple(deal) for deal in deals] == [
        ("CLOSED", "OPERATOR_VERIFIED_REJECTED_ENTRY")
    ]
    assert tuple(audit) == ("ok", "OPERATOR_VERIFIED_REJECTED_ENTRY")


@pytest.mark.parametrize(
    "overrides",
    [
        {"authoritative_balance": Decimal("5")},
        {"matching_open_orders": 1},
        {"matching_trades": 1},
        {"identity_verified": False},
    ],
)
def test_refuses_without_clean_remote_evidence(tmp_path, overrides):
    _base, repo, intent_id, _event_id = _rejected_entry(tmp_path)

    with pytest.raises(RuntimeError):
        _resolve(repo, intent_id, **overrides)

    assert repo.intent(intent_id)["state"] == "RECONCILIATION_REQUIRED"


def test_refuses_an_ambiguous_transport_failure(tmp_path):
    # A timeout or dropped connection may have reached the matching engine.
    _base, repo, intent_id, _event_id = _rejected_entry(
        tmp_path, exception=TransportError("Request failed")
    )

    with pytest.raises(RuntimeError, match="not an HTTP rejection"):
        _resolve(repo, intent_id)

    assert repo.intent(intent_id)["state"] == "RECONCILIATION_REQUIRED"


def test_refuses_an_intent_with_a_remote_order_id(tmp_path):
    _base, repo, intent_id, _event_id = _rejected_entry(
        tmp_path, remote_order_id="0xorder"
    )

    with pytest.raises(RuntimeError, match="remote_order_id"):
        _resolve(repo, intent_id)

    assert repo.intent(intent_id)["state"] == "RECONCILIATION_REQUIRED"
