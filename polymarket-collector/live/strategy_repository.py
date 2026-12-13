from __future__ import annotations

import time

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
import sqlite3
import uuid
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .order_book import canonical_decimal, decimal_value
from .recovery_policy import (
    GLOBAL_HARD_STOP_REASONS, UNKNOWN_OBSERVATION_WINDOW_SECONDS,
    IncidentScope, PauseState, ReleasePolicy, SafetyTier, is_known_reason,
    recovery_policy,
)
from .repository import LiveRepository, now_iso, row_to_dict


FINAL_INTENT_STATES = {
    "FILLED", "PARTIAL_FINAL", "ZERO_FILL", "CANCELED", "REJECTED", "FAILED", "SETTLED", "REDEEMED"
}
OPEN_POSITION_STATES = {
    "OPEN", "TP_OPEN", "EXITING", "EXIT_RECONCILIATION_REQUIRED", "DUST",
}
SENSITIVE_KEYS = {
    "private_key", "apikey", "api_key", "api_secret", "secret", "passphrase",
    "signature", "authorization", "cookie", "operator_token", "session_secret",
    "csrf_token", "x_live_operator_token", "x_live_csrf_token", "password",
    "credential", "credentials", "token_secret", "signing_secret", "mnemonic",
}


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in SENSITIVE_KEYS or lowered.endswith("_private_key"):
                result[str(key)] = "[REDACTED]"
            else:
                result[str(key)] = sanitize(item)
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    if isinstance(value, Decimal):
        return canonical_decimal(value)
    if isinstance(value, str):
        return re.sub(
            r"(?i)(private[_ -]?key|api[_ -]?secret|passphrase|authorization|signature|operator[_ -]?token|session[_ -]?secret|cookie|csrf[_ -]?token|password|credentials?|token[_ -]?secret|signing[_ -]?secret|mnemonic)(\s*[=:]\s*|\s+)[^\s,;]+",
            lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]",
            value,
        )
    return value


def stable_id(kind: str, identity: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"polymarket-live:{kind}:{identity}"))



def _event_has_ended(event_id: str, *, now: float | None = None) -> bool:
    """btc-updown-5m-<start epoch>: the market ends 300 s after its start."""
    try:
        start = int(str(event_id).rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return False
    return (time.time() if now is None else now) >= start + 300

class StrategyRepository:
    def __init__(self, base: LiveRepository):
        self.base = base
        self._inflight_submission_intents: set[str] = set()

    def migrate(self, *, pause_entries_default: bool = True) -> None:
        with self.base.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS live_event_states (
                    event_id TEXT PRIMARY KEY,
                    condition_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    locked_side TEXT,
                    locked_token_id TEXT,
                    lock_reason TEXT NOT NULL,
                    entry_intent_id TEXT UNIQUE,
                    locked_at TEXT NOT NULL,
                    resolved_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS live_strategy_intents (
                    intent_id TEXT PRIMARY KEY,
                    correlation_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    position_id TEXT,
                    action TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    token_id TEXT,
                    side TEXT,
                    state TEXT NOT NULL,
                    order_type TEXT,
                    requested_amount_text TEXT,
                    requested_shares_text TEXT,
                    price_limit_text TEXT,
                    max_spend_text TEXT,
                    filled_shares_text TEXT NOT NULL DEFAULT '0',
                    average_price_text TEXT,
                    fee_text TEXT NOT NULL DEFAULT '0',
                    remaining_shares_text TEXT NOT NULL DEFAULT '0',
                    remote_order_id TEXT UNIQUE,
                    transaction_hash TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_book_hash TEXT,
                    reason_code TEXT,
                    normalized_error TEXT,
                    created_at TEXT NOT NULL,
                    submitted_at TEXT,
                    final_at TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(event_id) REFERENCES live_event_states(event_id)
                );
                DROP INDEX IF EXISTS idx_live_strategy_one_entry;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_live_strategy_one_unresolved_entry
                ON live_strategy_intents(event_id)
                WHERE action = 'ENTRY'
                  AND state NOT IN (
                    'FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED','REJECTED',
                    'FAILED','SETTLED','REDEEMED'
                  );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_live_strategy_one_active_exit
                ON live_strategy_intents(position_id)
                WHERE action = 'EXIT'
                  AND state NOT IN ('FILLED','ZERO_FILL','CANCELED','REJECTED','FAILED','SETTLED');
                CREATE INDEX IF NOT EXISTS idx_live_strategy_intents_event_action_state
                ON live_strategy_intents(event_id, action, state);

                CREATE TABLE IF NOT EXISTS live_order_attempts (
                    record_id TEXT PRIMARY KEY,
                    attempt_id TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    event_id TEXT,
                    condition_id TEXT,
                    token_id TEXT,
                    intent_id TEXT,
                    position_id TEXT,
                    deal_id TEXT,
                    operation TEXT NOT NULL,
                    purpose TEXT,
                    side TEXT,
                    order_type TEXT,
                    requested_price_text TEXT,
                    requested_size_text TEXT,
                    requested_amount_text TEXT,
                    max_price_text TEXT,
                    max_spend_text TEXT,
                    intent_state_before TEXT,
                    intent_state_after TEXT,
                    result_status TEXT NOT NULL,
                    success INTEGER,
                    remote_order_id TEXT,
                    transaction_hash TEXT,
                    exception_type TEXT,
                    exception_message TEXT,
                    error_code TEXT,
                    http_status INTEGER,
                    request_json TEXT NOT NULL DEFAULT '{}',
                    normalized_json TEXT,
                    response_json TEXT,
                    error_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_live_order_attempts_attempt
                ON live_order_attempts(attempt_id, occurred_at, record_id);
                CREATE INDEX IF NOT EXISTS idx_live_order_attempts_event
                ON live_order_attempts(event_id, occurred_at, record_id);
                CREATE INDEX IF NOT EXISTS idx_live_order_attempts_intent
                ON live_order_attempts(intent_id, occurred_at, record_id);
                CREATE INDEX IF NOT EXISTS idx_live_order_attempts_remote
                ON live_order_attempts(remote_order_id, occurred_at, record_id);

                CREATE TABLE IF NOT EXISTS live_strategy_fills (
                    fill_id TEXT PRIMARY KEY,
                    intent_id TEXT NOT NULL,
                    remote_trade_id TEXT UNIQUE,
                    shares_text TEXT NOT NULL,
                    price_text TEXT NOT NULL,
                    fee_text TEXT NOT NULL DEFAULT '0',
                    fee_verification_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                    fee_source TEXT,
                    status TEXT NOT NULL,
                    transaction_hash TEXT,
                    matched_at TEXT,
                    settled_at TEXT,
                    raw_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(intent_id) REFERENCES live_strategy_intents(intent_id)
                );

                CREATE TABLE IF NOT EXISTS live_strategy_entry_audit (
                    intent_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    condition_id TEXT,
                    token_id TEXT,
                    side TEXT,
                    signal_price_text TEXT,
                    signal_observed_at TEXT,
                    signal_exchange_timestamp_ms INTEGER,
                    signal_book_generation INTEGER,
                    signal_book_hash TEXT,
                    signal_market_age_ms INTEGER,
                    revalidation_result TEXT,
                    revalidation_ask_text TEXT,
                    revalidation_age_ms INTEGER,
                    revalidation_generation INTEGER,
                    signal_age_ms INTEGER,
                    submitted_at TEXT,
                    clob_status TEXT,
                    fill_price_text TEXT,
                    fill_shares_text TEXT,
                    signal_to_fill_ms INTEGER,
                    fill_deviation_text TEXT,
                    entry_validity TEXT,
                    hot_state_published_at TEXT,
                    first_exit_evaluation_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS live_strategy_exit_audit (
                    exit_audit_id TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL,
                    episode_seq INTEGER NOT NULL DEFAULT 1,
                    deal_id TEXT,
                    event_id TEXT NOT NULL,
                    condition_id TEXT,
                    token_id TEXT,
                    entry_intent_id TEXT,
                    exit_intent_id TEXT,
                    exit_purpose TEXT,
                    min_price_floor_text TEXT,
                    cross_detected_at TEXT,
                    cross_exchange_timestamp_ms INTEGER,
                    cross_book_generation INTEGER,
                    cross_book_hash TEXT,
                    cross_book_age_ms INTEGER,
                    cross_receive_latency_ms INTEGER,
                    cross_best_bid_text TEXT,
                    cross_best_bid_size_text TEXT,
                    cross_trigger_id TEXT,
                    cross_frame_source TEXT,
                    latched_at TEXT,
                    latch_best_bid_text TEXT,
                    latch_exchange_timestamp_ms INTEGER,
                    latch_book_generation INTEGER,
                    latch_book_hash TEXT,
                    latch_book_age_ms INTEGER,
                    latch_source TEXT,
                    latch_liquidity_hash TEXT,
                    tp_cancel_intent_id TEXT,
                    tp_cancel_started_at TEXT,
                    tp_cancel_confirmed_at TEXT,
                    tp_cancel_result TEXT,
                    prior_exit_cancel_intent_id TEXT,
                    prior_exit_cancel_result TEXT,
                    submitted_at TEXT,
                    submit_best_bid_text TEXT,
                    submit_best_bid_size_text TEXT,
                    submit_book_generation INTEGER,
                    submit_book_hash TEXT,
                    submit_book_age_ms INTEGER,
                    submit_frame_hash TEXT,
                    requested_shares_text TEXT,
                    clob_status TEXT,
                    remote_order_id TEXT,
                    expected_vwap_at_submit_text TEXT,
                    expected_vwap_method TEXT,
                    expected_fillable_shares_text TEXT,
                    first_fill_at TEXT,
                    last_fill_at TEXT,
                    actual_fill_shares_text TEXT,
                    actual_fill_vwap_text TEXT,
                    actual_fill_fees_text TEXT,
                    detection_latency_ms INTEGER,
                    execution_latency_ms INTEGER,
                    frame_to_submit_ms INTEGER,
                    stop_to_submit_latency_ms INTEGER,
                    first_eval_latency_ms INTEGER,
                    settlement_wait INTEGER NOT NULL DEFAULT 0,
                    cross_count INTEGER NOT NULL DEFAULT 1,
                    uncross_count INTEGER NOT NULL DEFAULT 0,
                    min_bid_seen_text TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    loss_detection_text TEXT,
                    loss_execution_text TEXT,
                    loss_fill_text TEXT,
                    root_cause TEXT,
                    primary_cause TEXT,
                    exit_outcome TEXT NOT NULL DEFAULT 'PENDING',
                    technical_behavior TEXT,
                    classified_at TEXT,
                    classifier_version TEXT,
                    evidence_quality TEXT NOT NULL DEFAULT 'PENDING',
                    deep_capture INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(position_id, episode_seq)
                );

                CREATE TABLE IF NOT EXISTS live_strategy_exit_book_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    exit_audit_id TEXT NOT NULL,
                    position_id TEXT NOT NULL,
                    exit_intent_id TEXT,
                    phase TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    materialized_at TEXT,
                    book_source TEXT,
                    book_generation INTEGER,
                    book_update_number INTEGER,
                    book_message_hash TEXT,
                    exchange_timestamp_ms INTEGER,
                    exchange_age_ms INTEGER,
                    receive_latency_ms INTEGER,
                    best_bid_text TEXT,
                    best_ask_text TEXT,
                    best_bid_size_text TEXT,
                    bids_json TEXT,
                    asks_json TEXT,
                    level_count INTEGER,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(exit_audit_id, phase)
                );

                CREATE TABLE IF NOT EXISTS live_strategy_entry_book_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    entry_intent_id TEXT NOT NULL,
                    event_id TEXT,
                    phase TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    materialized_at TEXT,
                    book_source TEXT,
                    book_generation INTEGER,
                    book_update_number INTEGER,
                    book_message_hash TEXT,
                    exchange_timestamp_ms INTEGER,
                    exchange_age_ms INTEGER,
                    receive_latency_ms INTEGER,
                    best_bid_text TEXT,
                    best_ask_text TEXT,
                    best_bid_size_text TEXT,
                    bids_json TEXT,
                    asks_json TEXT,
                    level_count INTEGER,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    cumulative_depth_json TEXT,
                    sim_exit_json TEXT,
                    full_ladder_captured_synchronously INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(entry_intent_id, phase)
                );

                CREATE TABLE IF NOT EXISTS live_strategy_positions (
                    position_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    condition_id TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    state TEXT NOT NULL,
                    acquired_shares_text TEXT NOT NULL,
                    remaining_shares_text TEXT NOT NULL,
                    sellable_shares_text TEXT NOT NULL,
                    dust_shares_text TEXT NOT NULL DEFAULT '0',
                    average_entry_price_text TEXT NOT NULL,
                    cost_all_in_text TEXT NOT NULL,
                    entry_fees_text TEXT NOT NULL DEFAULT '0',
                    exit_value_text TEXT NOT NULL DEFAULT '0',
                    exit_fees_text TEXT NOT NULL DEFAULT '0',
                    realized_pnl_text TEXT NOT NULL DEFAULT '0',
                    stop_stage INTEGER NOT NULL DEFAULT 0,
                    tp_intent_id TEXT,
                    active_exit_intent_id TEXT,
                    last_exit_book_hash TEXT,
                    redeem_intent_id TEXT,
                    resolved_winner INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    closed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_live_strategy_positions_token_created
                ON live_strategy_positions(token_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS live_quarantines (
                    quarantine_id TEXT PRIMARY KEY,
                    incident_scope TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    position_id TEXT,
                    token_id TEXT,
                    event_id TEXT,
                    condition_id TEXT,
                    reason_code TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    operator_action_required INTEGER NOT NULL DEFAULT 0,
                    global_entry_halt_required INTEGER NOT NULL DEFAULT 0,
                    before_state TEXT,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    resolved_at TEXT,
                    resolution_reason TEXT,
                    occurrence_count INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_live_quarantine_open
                ON live_quarantines(
                    incident_scope,entity_type,entity_id,reason_code
                ) WHERE status='OPEN';
                CREATE INDEX IF NOT EXISTS idx_live_quarantine_position
                ON live_quarantines(position_id,status,last_seen_at);
                CREATE INDEX IF NOT EXISTS idx_live_quarantine_status
                ON live_quarantines(status,last_seen_at);

                CREATE TABLE IF NOT EXISTS live_strategy_deals (
                    deal_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    position_id TEXT,
                    state TEXT NOT NULL,
                    outcome TEXT,
                    trigger_price_text TEXT,
                    entry_intent_id TEXT,
                    total_fees_text TEXT NOT NULL DEFAULT '0',
                    fee_verification_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                    fee_source TEXT,
                    realized_pnl_text TEXT NOT NULL DEFAULT '0',
                    final_reason TEXT,
                    opened_at TEXT,
                    closed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS live_audit_timeline (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    category TEXT NOT NULL,
                    component TEXT NOT NULL,
                    source TEXT NOT NULL,
                    event_id TEXT,
                    condition_id TEXT,
                    token_id TEXT,
                    side TEXT,
                    rule_id TEXT,
                    deal_id TEXT,
                    correlation_id TEXT,
                    intent_id TEXT,
                    order_id TEXT,
                    fill_id TEXT,
                    transaction_hash TEXT,
                    requested_action TEXT,
                    reason_code TEXT,
                    previous_state TEXT,
                    new_state TEXT,
                    result_status TEXT NOT NULL,
                    requested_amount_text TEXT,
                    requested_shares_text TEXT,
                    filled_shares_text TEXT,
                    average_price_text TEXT,
                    fees_text TEXT,
                    remaining_shares_text TEXT,
                    pnl_text TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    parameters_json TEXT NOT NULL DEFAULT '{}',
                    error_code TEXT,
                    error_message TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_live_timeline_time ON live_audit_timeline(id DESC);
                CREATE INDEX IF NOT EXISTS idx_live_timeline_event ON live_audit_timeline(event_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_live_timeline_order ON live_audit_timeline(order_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_live_timeline_filters
                ON live_audit_timeline(severity, category, result_status, reason_code, id DESC);

                CREATE TABLE IF NOT EXISTS live_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    entity_type TEXT,
                    entity_id TEXT,
                    message TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    acknowledged_at TEXT,
                    acknowledged_by TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    occurrence_count INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(fingerprint, active)
                );

                CREATE TABLE IF NOT EXISTS live_archive_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    archive_day TEXT NOT NULL,
                    object_name TEXT,
                    local_path TEXT,
                    manifest_path TEXT,
                    row_count INTEGER NOT NULL DEFAULT 0,
                    compressed_bytes INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT,
                    upload_generation TEXT,
                    readback_verified INTEGER NOT NULL DEFAULT 0,
                    local_rows_deleted INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )
            alert_columns = {
                "status": "TEXT NOT NULL DEFAULT 'OPEN'",
                "resolved_at": "TEXT",
                "resolution_reason": "TEXT",
                "recurrence_count": "INTEGER NOT NULL DEFAULT 0",
                "reopened_at": "TEXT",
                "notification_status": "TEXT NOT NULL DEFAULT 'PENDING'",
                "notification_attempts": "INTEGER NOT NULL DEFAULT 0",
                "notification_sent_at": "TEXT",
                "notification_last_error": "TEXT",
            }
            existing_alert_columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(live_alerts)"
                ).fetchall()
            }
            for column, definition in alert_columns.items():
                if column not in existing_alert_columns:
                    conn.execute(
                        f"ALTER TABLE live_alerts ADD COLUMN {column} {definition}"
                    )
            # P0 hardening — additive position columns for the invalid-entry
            # exit obligation and durable entry-policy classification.
            position_columns = {
                "entry_policy_status": "TEXT NOT NULL DEFAULT 'VALID'",
                "exit_obligation_reason": "TEXT",
            }
            existing_position_columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(live_strategy_positions)"
                ).fetchall()
            }
            for column, definition in position_columns.items():
                if column not in existing_position_columns:
                    conn.execute(
                        "ALTER TABLE live_strategy_positions "
                        f"ADD COLUMN {column} {definition}"
                    )
            # Additive columns for the exit-audit table (safe if it predates them).
            exit_audit_columns = {
                "settlement_wait": "INTEGER NOT NULL DEFAULT 0",
                "latch_exchange_timestamp_ms": "INTEGER",
                # Entry-liquidity parity: spread + cumulative bid depth at the
                # SUBMIT phase, computed by the exit-forensics drain task.
                "submit_best_ask_text": "TEXT",
                "submit_depth_at_066_text": "TEXT",
                "submit_depth_at_060_text": "TEXT",
                "submit_depth_at_055_text": "TEXT",
                "submit_depth_at_046_text": "TEXT",
                "full_ladder_captured_synchronously":
                    "INTEGER NOT NULL DEFAULT 0",
            }
            existing_exit_audit_columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(live_strategy_exit_audit)"
                ).fetchall()
            }
            for column, definition in exit_audit_columns.items():
                if column not in existing_exit_audit_columns:
                    conn.execute(
                        "ALTER TABLE live_strategy_exit_audit "
                        f"ADD COLUMN {column} {definition}"
                    )
            # Additive columns for the entry-audit table: bid-side liquidity /
            # simulated-exit metrics captured at entry time. Written only by the
            # async entry-liquidity drain task, never on the BUY submission path.
            entry_audit_columns = {
                "signal_best_bid_text": "TEXT",
                "signal_best_bid_size_text": "TEXT",
                "signal_best_ask_text": "TEXT",
                "signal_spread_text": "TEXT",
                "reval_best_bid_text": "TEXT",
                "reval_best_bid_size_text": "TEXT",
                "reval_best_ask_text": "TEXT",
                "reval_spread_text": "TEXT",
                "reval_book_age_ms": "INTEGER",
                "reval_book_generation": "INTEGER",
                "reval_book_hash": "TEXT",
                "submit_best_bid_text": "TEXT",
                "submit_best_bid_size_text": "TEXT",
                "submit_best_ask_text": "TEXT",
                "submit_spread_text": "TEXT",
                "submit_book_age_ms": "INTEGER",
                "submit_book_generation": "INTEGER",
                "submit_book_hash": "TEXT",
                "fill_best_bid_text": "TEXT",
                "fill_book_age_ms": "INTEGER",
                "entry_liquidity_captured_at": "TEXT",
                "entry_liquidity_phase_primary": "TEXT",
                "liquidity_bucket_levels_text": "TEXT",
                "liquidity_buffer_multiples_text": "TEXT",
                "depth_at_066_text": "TEXT",
                "depth_at_060_text": "TEXT",
                "depth_at_055_text": "TEXT",
                "depth_at_046_text": "TEXT",
                "sim_exit_shares_text": "TEXT",
                "sim_exit_vwap_text": "TEXT",
                "sim_exit_method": "TEXT",
                "sim_exit_fillable_shares_text": "TEXT",
                "sim_exit_worst_price_text": "TEXT",
                "sim_exit_slippage_text": "TEXT",
                "sim_exit_buffers_json": "TEXT",
                "entry_liquidity_deep_capture": "INTEGER NOT NULL DEFAULT 0",
                "entry_liquidity_evidence_quality":
                    "TEXT NOT NULL DEFAULT 'PENDING'",
                "full_ladder_captured_synchronously":
                    "INTEGER NOT NULL DEFAULT 0",
            }
            existing_entry_audit_columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(live_strategy_entry_audit)"
                ).fetchall()
            }
            for column, definition in entry_audit_columns.items():
                if column not in existing_entry_audit_columns:
                    conn.execute(
                        "ALTER TABLE live_strategy_entry_audit "
                        f"ADD COLUMN {column} {definition}"
                    )
            # BTC reference (Chainlink) snapshots on the deal row: entry values
            # written right after the reservation, exit values after the
            # closing fill. Both are written off the trading hot path.
            deal_btc_columns = {
                "btc_open_price_text": "TEXT",
                "btc_open_tick_ts_ms": "INTEGER",
                "btc_entry_price_text": "TEXT",
                "btc_entry_ts_ms": "INTEGER",
                "btc_entry_age_ms": "INTEGER",
                "btc_entry_directional_delta_usd": "TEXT",
                "btc_gate_reason": "TEXT",
                "btc_gate_mode": "TEXT",
                "btc_entry_missing_reason": "TEXT",
                "btc_exit_price_text": "TEXT",
                "btc_exit_ts_ms": "INTEGER",
                "btc_exit_age_ms": "INTEGER",
                "btc_exit_directional_delta_usd": "TEXT",
                "btc_exit_type": "TEXT",
                "btc_exit_missing_reason": "TEXT",
                # Chainlink 60s TWAP next to the spot values (calibration only).
                "btc_entry_twap_text": "TEXT",
                "btc_exit_twap_text": "TEXT",
                # 1 when the exit left an unsellable residual (deal state DUST).
                "btc_exit_dust_residual": "INTEGER",
            }
            existing_deal_columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(live_strategy_deals)"
                ).fetchall()
            }
            for column, definition in deal_btc_columns.items():
                if column not in existing_deal_columns:
                    conn.execute(
                        "ALTER TABLE live_strategy_deals "
                        f"ADD COLUMN {column} {definition}"
                    )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_btc_event_reference (
                    event_id TEXT PRIMARY KEY,
                    window_start INTEGER NOT NULL,
                    open_price_text TEXT,
                    open_tick_ts_ms INTEGER,
                    open_received_at TEXT,
                    close_price_text TEXT,
                    close_tick_ts_ms INTEGER,
                    derived_outcome TEXT NOT NULL DEFAULT 'UNKNOWN',
                    actual_outcome TEXT,
                    outcome_match INTEGER,
                    feed_gaps_in_window INTEGER NOT NULL DEFAULT 0,
                    feed_stalls_in_window INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_btc_event_reference_window "
                "ON live_btc_event_reference(window_start DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_btc_gate_evaluations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    source TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    trading_state TEXT,
                    side_outcome TEXT,
                    token_id TEXT,
                    mode TEXT NOT NULL,
                    open_price_text TEXT,
                    current_price_text TEXT,
                    current_payload_ts_ms INTEGER,
                    current_age_ms INTEGER,
                    delta_usd TEXT,
                    directional_delta_usd TEXT,
                    first_directional_delta_usd TEXT,
                    max_directional_delta_usd TEXT,
                    min_directional_delta_usd TEXT,
                    remaining_seconds TEXT,
                    allowed INTEGER NOT NULL,
                    would_block INTEGER NOT NULL,
                    intent_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(event_id, side, source, reason)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_btc_gate_eval_time "
                "ON live_btc_gate_evaluations(last_seen_at DESC)"
            )
            added_btc_columns = {
                "live_btc_event_reference": {
                    # derived_outcome = close TWAP >= open (spot), per the
                    # TWAP resolution rule; the two variants below keep the
                    # spot-only and TWAP-only readings for comparison.
                    "open_twap_text": "TEXT",
                    "close_twap_text": "TEXT",
                    "close_twap_ts_ms": "INTEGER",
                    "derived_outcome_spot": "TEXT NOT NULL DEFAULT 'UNKNOWN'",
                    "derived_outcome_twap_open": "TEXT NOT NULL DEFAULT 'UNKNOWN'",
                },
                "live_btc_gate_evaluations": {
                    # Re-check measurement: after a (would-)block, did the BTC
                    # move cross the minimum while the ask stayed at 0.74?
                    "ask_left_074_at": "TEXT",
                    "delta_crossed_min_while_at_074": "INTEGER",
                    "crossed_at": "TEXT",
                    "directional_delta_at_cross": "TEXT",
                    "watch_end_reason": "TEXT",
                    "watch_ended_at": "TEXT",
                },
            }
            for table, columns in added_btc_columns.items():
                present = {
                    str(row[1])
                    for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                for column, definition in columns.items():
                    if column not in present:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_entry_audit_event "
                "ON live_strategy_entry_audit(event_id, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_exit_audit_event "
                "ON live_strategy_exit_audit(event_id, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_exit_audit_outcome "
                "ON live_strategy_exit_audit(exit_outcome, evidence_quality, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_exit_audit_position "
                "ON live_strategy_exit_audit(position_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_exit_audit_intent "
                "ON live_strategy_exit_audit(exit_intent_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_exit_book_snap_position "
                "ON live_strategy_exit_book_snapshots(position_id, phase)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_entry_audit_intent "
                "ON live_strategy_entry_audit(intent_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_entry_audit_cond "
                "ON live_strategy_entry_audit(condition_id, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_entry_book_snap_intent "
                "ON live_strategy_entry_book_snapshots(entry_intent_id, phase)"
            )
            conn.execute(
                "UPDATE live_alerts SET status=CASE "
                "WHEN active=1 THEN 'OPEN' "
                "WHEN acknowledged_at IS NOT NULL THEN 'ACKNOWLEDGED' "
                "ELSE 'RESOLVED' END "
                "WHERE status IS NULL OR status='' "
                "OR (active=0 AND status='OPEN')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_alert_lifecycle "
                "ON live_alerts(status,severity,last_seen_at DESC)"
            )
            # Additive indexes for incremental trade reconciliation: the trade
            # watermark bootstrap reads the newest persisted match_time, and the
            # maker-fill drift sweep reads only recently created fills. Without
            # them both degrade into full scans as the fill table grows.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_fills_matched_at "
                "ON live_strategy_fills(matched_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_fills_created_at "
                "ON live_strategy_fills(created_at DESC)"
            )
            # mark_reconciled_provenance joins fills to intents by intent_id on
            # the event loop after every reconciliation; without this it scans
            # the fill table per deal (seconds-long loop stalls at ~1.7k deals).
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_strategy_fills_intent_id "
                "ON live_strategy_fills(intent_id)"
            )
            conn.execute("DROP INDEX IF EXISTS idx_live_strategy_one_active_exit")
            conn.execute(
                """
                CREATE UNIQUE INDEX idx_live_strategy_one_active_exit
                ON live_strategy_intents(position_id)
                WHERE action = 'EXIT'
                  AND state NOT IN (
                    'FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED','REJECTED','FAILED','SETTLED'
                  )
                """
            )
            defaults = {
                "pause_entries": "true" if pause_entries_default else "false",
                "pause_owner": "STARTUP" if pause_entries_default else "NONE",
                "pause_reason": "CONFIGURED_STARTUP_PAUSE" if pause_entries_default else "",
                "pause_auto_recoverable": "false",
                "pause_last_release_reason": "",
                "canary_armed": "false",
                "canary_consumed": "false",
                "strategy_readiness": "NOT_READY",
                "strategy_block_reason": "STARTUP_RECONCILIATION_REQUIRED",
                "order_heartbeat_status": "DISABLED",
                "last_successful_reconciliation_at": "",
                "last_archive_at": "",
                "operator_action_required": "false",
                "operator_action_reason": "",
                "global_entry_halt_required": "false",
                "global_entry_halt_reason": "",
                "incident_scope": "UNKNOWN",
                "quarantined_positions_count": "0",
                "quarantine_last_at": "",
                "auto_repair_last_at": "",
                "auto_repair_count_24h": "0",
                "unknown_cause_first_seen_at": "",
                "unknown_cause_reason": "",
            }
            for key, value in defaults.items():
                conn.execute(
                    """
                    INSERT INTO live_system_state(key,value,updated_at) VALUES(?,?,?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (key, value, now_iso()),
                )
            pause_rows = conn.execute(
                "SELECT key,value,updated_at FROM live_system_state "
                "WHERE key IN ('pause_entries','pause_owner','pause_reason')"
            ).fetchall()
            pause_legacy = {
                str(row["key"]): {
                    "value": str(row["value"]),
                    "updated_at": str(row["updated_at"]),
                }
                for row in pause_rows
            }
            is_paused = (
                pause_legacy.get("pause_entries", {}).get("value", "true").lower()
                == "true"
            )
            legacy_reason = pause_legacy.get("pause_reason", {}).get("value", "")
            legacy_policy = recovery_policy(legacy_reason)
            legacy_acquired_at = pause_legacy.get(
                "pause_entries", {}
            ).get("updated_at", now_iso())
            recovery_defaults = {
                "pause_state": (
                    PauseState.PAUSED_MANUAL_ONLY
                    if is_paused
                    and legacy_policy.release_policy == ReleasePolicy.MANUAL_ONLY
                    else PauseState.PAUSED_RECOVERING
                    if is_paused
                    else PauseState.TRADING
                ),
                "pause_cause": legacy_reason,
                "release_policy": legacy_policy.release_policy,
                "pause_generation": "1" if is_paused else "0",
                "pause_acquired_at": legacy_acquired_at if is_paused else "",
                "pause_updated_at": legacy_acquired_at if is_paused else "",
                "pause_eligible_since": "",
                "pause_last_recovery_attempt_at": "",
                "pause_last_release_at": "",
                "recovery_attempt_count": "0",
                "recovery_status": "PAUSED" if is_paused else "HEALTHY",
                "recovery_engine_status": "STARTING",
                "recovery_blockers_json": "[]",
                "recovery_stability_elapsed_ms": "0",
                "recovery_last_action": "",
                "recovery_last_result": "",
                "recovery_financial_verified_generation": "",
                "last_successful_heartbeat_at": "",
                "last_auto_recovery_at": "",
            }
            for key, value in recovery_defaults.items():
                conn.execute(
                    "INSERT INTO live_system_state(key,value,updated_at) "
                    "VALUES(?,?,?) ON CONFLICT(key) DO NOTHING",
                    (key, str(value), now_iso()),
                )
            bug_rows = conn.execute(
                "SELECT key,value FROM live_system_state WHERE key IN "
                "('pause_entries','pause_cause','release_policy',"
                "'pause_generation','recovery_attempt_count')"
            ).fetchall()
            bug_state = {
                str(row["key"]): str(row["value"]) for row in bug_rows
            }
            if (
                bug_state.get("pause_entries", "false").lower() == "true"
                and bug_state.get("pause_cause") == "STRATEGY_NOT_READY"
                and bug_state.get("release_policy")
                == ReleasePolicy.MANUAL_ONLY
            ):
                repaired_at = now_iso()
                generation = int(
                    bug_state.get("pause_generation", "0") or 0
                ) + 1
                attempts = int(
                    bug_state.get("recovery_attempt_count", "0") or 0
                ) + 1
                self.base.set_states_on_connection(
                    conn,
                    {
                        "pause_cause": "MARKET_DATA_NOT_READY",
                        "pause_reason": "MARKET_DATA_NOT_READY",
                        "release_policy": ReleasePolicy.AUTO_WHEN_CLEAN,
                        "pause_state": PauseState.PAUSED_RECOVERING,
                        "pause_generation": str(generation),
                        "pause_acquired_at": repaired_at,
                        "pause_updated_at": repaired_at,
                        "pause_eligible_since": "",
                        "pause_auto_recoverable": "true",
                        "recovery_attempt_count": str(attempts),
                        "recovery_status": "RECOVERING",
                        "recovery_blockers_json": "[]",
                        "recovery_last_action": (
                            "MIGRATE_STRATEGY_READINESS_CLASSIFICATION"
                        ),
                        "recovery_last_result": "RECLASSIFIED_TRANSIENT",
                    },
                    "migration",
                )
                conn.execute(
                    "INSERT INTO live_audit_log "
                    "(occurred_at,actor,action,status,reason,details_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        repaired_at, "migration",
                        "pause_policy_reclassified", "ok",
                        "STRATEGY_NOT_READY",
                        json.dumps(
                            {
                                "new_reason": "MARKET_DATA_NOT_READY",
                                "generation": generation,
                                "release_policy": (
                                    ReleasePolicy.AUTO_WHEN_CLEAN
                                ),
                            },
                            sort_keys=True,
                        ),
                    ),
                )
            conn.commit()

    def repair_terminal_dust_slots(
        self, *, actor: str = "startup_reconciliation"
    ) -> list[dict[str, Any]]:
        """Close legacy post-exit dust without hiding unresolved exposure.

        A DUST position is eligible only when the matching deal already has a
        durable terminal timestamp, no shares are sellable, and every intent
        attached to the position is final. Entry-created dust deliberately has
        no terminal deal timestamp and therefore remains fail-closed.
        """
        repaired: list[dict[str, Any]] = []
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT
                    p.position_id,
                    p.event_id,
                    p.condition_id,
                    p.token_id,
                    p.outcome,
                    p.remaining_shares_text,
                    p.sellable_shares_text,
                    d.closed_at AS terminal_closed_at
                FROM live_strategy_positions AS p
                JOIN live_strategy_deals AS d
                  ON d.event_id = p.event_id
                WHERE p.state = 'DUST'
                  AND p.closed_at IS NULL
                  AND CAST(COALESCE(p.sellable_shares_text, '0') AS REAL) <= 0
                  AND d.state = 'DUST'
                  AND d.closed_at IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1
                      FROM live_strategy_intents AS i
                      WHERE i.position_id = p.position_id
                        AND i.state NOT IN (
                            'FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED',
                            'REJECTED','FAILED','SETTLED','REDEEMED'
                        )
                  )
                ORDER BY p.created_at
                """
            ).fetchall()
            for row in rows:
                closed_at = str(row["terminal_closed_at"])
                cursor = conn.execute(
                    """
                    UPDATE live_strategy_positions
                    SET closed_at = ?, updated_at = ?
                    WHERE position_id = ?
                      AND state = 'DUST'
                      AND closed_at IS NULL
                      AND CAST(COALESCE(sellable_shares_text, '0') AS REAL) <= 0
                    """,
                    (closed_at, now_iso(), str(row["position_id"])),
                )
                if cursor.rowcount:
                    repaired.append(row_to_dict(row) or {})
            conn.commit()

        for row in repaired:
            self.timeline(
                severity="WARNING",
                category="RECONCILIATION",
                component="strategy_state_repair",
                source=actor,
                event_id=str(row.get("event_id") or ""),
                condition_id=str(row.get("condition_id") or ""),
                token_id=str(row.get("token_id") or ""),
                side=str(row.get("outcome") or ""),
                deal_id=stable_id("deal", str(row.get("event_id") or "")),
                requested_action="CLOSE_TERMINAL_DUST_SLOT",
                reason_code="TERMINAL_DUST_CLOSED_AT_REPAIRED",
                previous_state="DUST_OPEN_SLOT",
                new_state="DUST_CLOSED_SLOT",
                result_status="REPAIRED",
                remaining_shares_text=str(
                    row.get("remaining_shares_text") or "0"
                ),
                parameters_json={
                    "position_id": row.get("position_id"),
                    "sellable_shares_text": row.get("sellable_shares_text"),
                    "closed_at": row.get("terminal_closed_at"),
                },
            )
        if repaired:
            self.base.audit(
                actor,
                "repair_terminal_dust_slots",
                "ok",
                details={"repaired": len(repaired)},
            )
        return repaired

    def terminalize_exit_residue(
        self,
        *,
        position_id: str,
        authoritative_balance: Decimal,
        min_order_size: Decimal,
        actor: str,
        evidence_source: str,
        market_resolved: bool = False,
        winning_asset_id: str | None = None,
    ) -> dict[str, Any]:
        """Close a proven, non-actionable post-exit remainder as DUST.

        This is deliberately narrower than generic DUST handling. A partial
        entry, an unresolved/unknown SELL, a winner awaiting redemption, or a
        remainder large enough for a legal order stays fail-closed.
        """
        reason = "TERMINAL_EXIT_RESIDUE_BELOW_MIN_ORDER"
        ts = now_iso()
        blockers: list[str] = []
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            position = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (str(position_id),),
            ).fetchone()
            if position is None:
                conn.rollback()
                raise KeyError(position_id)

            before = row_to_dict(position) or {}
            state = str(position["state"] or "").upper()
            token_id = str(position["token_id"] or "")
            remaining = (
                decimal_value(position["remaining_shares_text"])
                or Decimal("0")
            )
            if state != "EXITING":
                blockers.append("POSITION_NOT_POST_EXITING")
            if remaining <= 0:
                blockers.append("NO_POSITIVE_RESIDUE")
            if min_order_size <= 0 or remaining >= min_order_size:
                blockers.append("RESIDUE_IS_ACTIONABLE")
            if authoritative_balance < 0 or authoritative_balance != remaining:
                blockers.append("AUTHORITATIVE_BALANCE_MISMATCH")
            if (
                market_resolved
                and winning_asset_id
                and token_id == str(winning_asset_id)
            ):
                blockers.append("RESOLVED_WINNER_REQUIRES_REDEMPTION")

            intent_rows = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE position_id=? "
                "AND action IN ('EXIT','TP') ORDER BY created_at",
                (str(position_id),),
            ).fetchall()
            unresolved = [
                row for row in intent_rows
                if str(row["state"] or "").upper() not in FINAL_INTENT_STATES
            ]
            if unresolved:
                blockers.append("UNRESOLVED_EXIT_INTENT")
                if any(
                    row["submitted_at"]
                    or row["remote_order_id"]
                    or "RECONCILIATION" in str(row["state"] or "").upper()
                    or "UNKNOWN" in str(row["normalized_error"] or "").upper()
                    for row in unresolved
                ):
                    blockers.append("UNRESOLVED_SUBMITTED_SELL")

            intents_by_id = {
                str(row["intent_id"]): row for row in intent_rows
            }
            for pointer in (
                position["active_exit_intent_id"], position["tp_intent_id"]
            ):
                if not pointer:
                    continue
                linked = intents_by_id.get(str(pointer))
                if linked is None:
                    blockers.append("ORPHANED_EXIT_INTENT_POINTER")
                elif str(linked["state"] or "").upper() not in FINAL_INTENT_STATES:
                    blockers.append("ACTIVE_EXIT_INTENT_POINTER")

            confirmed_exit_intent_id = ""
            for intent in intent_rows:
                intent_id = str(intent["intent_id"])
                if (
                    str(intent["state"] or "").upper() not in FINAL_INTENT_STATES
                    or (
                        decimal_value(intent["filled_shares_text"])
                        or Decimal("0")
                    ) <= 0
                ):
                    continue
                fill_rows = conn.execute(
                    "SELECT shares_text FROM live_strategy_fills "
                    "WHERE intent_id=?",
                    (intent_id,),
                ).fetchall()
                durable_filled = sum(
                    (
                        decimal_value(fill["shares_text"])
                        or Decimal("0")
                        for fill in fill_rows
                    ),
                    Decimal("0"),
                )
                if durable_filled > 0:
                    confirmed_exit_intent_id = intent_id
                    break
            if not confirmed_exit_intent_id or (
                decimal_value(position["exit_value_text"])
                or Decimal("0")
            ) <= 0:
                blockers.append("CONFIRMED_PARTIAL_EXIT_REQUIRED")

            quarantine = conn.execute(
                "SELECT quarantine_id FROM live_quarantines "
                "WHERE status='OPEN' AND (position_id=? OR token_id=?) LIMIT 1",
                (str(position_id), token_id),
            ).fetchone()
            if quarantine is not None:
                blockers.append("OPEN_QUARANTINE")

            blockers = list(dict.fromkeys(blockers))
            if blockers:
                conn.rollback()
                return {
                    "status": "not_eligible",
                    "position_id": str(position_id),
                    "blockers": blockers,
                }

            # Preserve all partial-exit accounting. The residue was not sold;
            # only its lifecycle/risk classification changes.
            conn.execute(
                """
                UPDATE live_strategy_positions
                SET state='DUST',
                    dust_shares_text=remaining_shares_text,
                    active_exit_intent_id=NULL,
                    tp_intent_id=NULL,
                    exit_obligation_reason=?,
                    closed_at=COALESCE(closed_at,?),
                    updated_at=?
                WHERE position_id=? AND state='EXITING'
                """,
                (reason, ts, ts, str(position_id)),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals
                SET state='DUST',final_reason=?,
                    closed_at=COALESCE(closed_at,?),updated_at=?
                WHERE event_id=?
                """,
                (reason, ts, ts, str(position["event_id"])),
            )
            conn.execute(
                "UPDATE live_event_states SET status='DUST',updated_at=? "
                "WHERE event_id=?",
                (ts, str(position["event_id"])),
            )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (str(position_id),),
            ).fetchone()
            after = row_to_dict(updated) or {}
            audit_evidence = sanitize({
                "position_id": str(position_id),
                "before": before,
                "after": after,
                "remaining": canonical_decimal(remaining),
                "min_order_size": canonical_decimal(min_order_size),
                "authoritative_balance": canonical_decimal(
                    authoritative_balance
                ),
                "evidence_source": str(evidence_source),
                "confirmed_exit_intent_id": confirmed_exit_intent_id,
                "market_resolved": bool(market_resolved),
                "winning_asset_id": str(winning_asset_id or ""),
            })
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "terminalize_exit_residue", "ok", reason,
                    json.dumps(audit_evidence, sort_keys=True),
                ),
            )
            conn.commit()

        self.timeline(
            severity="INFO",
            category="RECONCILIATION",
            component="strategy_state_repair",
            source=actor,
            event_id=str(before.get("event_id") or ""),
            condition_id=str(before.get("condition_id") or ""),
            token_id=token_id,
            side=str(before.get("outcome") or ""),
            deal_id=stable_id("deal", str(before.get("event_id") or "")),
            requested_action="TERMINALIZE_EXIT_RESIDUE",
            reason_code=reason,
            previous_state=state,
            new_state="DUST",
            result_status="REPAIRED",
            remaining_shares_text=canonical_decimal(remaining),
            parameters_json=audit_evidence,
        )
        return {
            "status": "repaired",
            "type": "terminal_exit_residue",
            "reason": reason,
            "position_id": str(position_id),
            "before_state": state,
            "after_state": "DUST",
            "remaining": canonical_decimal(remaining),
            "min_order_size": canonical_decimal(min_order_size),
            "authoritative_balance": canonical_decimal(
                authoritative_balance
            ),
        }

    def hot_state_snapshot(self) -> dict[str, Any]:
        """Load latency-sensitive strategy state using one SQLite connection.

        This is intended for periodic background refresh. Market-data frames
        must consume the returned RAM snapshot rather than opening SQLite
        connections for pause/kill/event-lock/exposure checks.
        """
        state_keys = (
            "pause_entries",
            "kill_switch",
            "canary_armed",
            "canary_consumed",
            "reconciliation_readiness",
        )

        with self.base.connect() as conn:
            placeholders = ",".join("?" for _ in state_keys)

            state_rows = conn.execute(
                f"""
                SELECT key,value
                FROM live_system_state
                WHERE key IN ({placeholders})
                """,
                state_keys,
            ).fetchall()

            # Only recent event locks are required by the live 5-minute
            # strategy. This avoids growing an unbounded RAM set over time.
            event_rows = conn.execute(
                """
                SELECT event_id
                FROM live_event_states
                WHERE status != 'ENTRY_ZERO_FILL'
                ORDER BY locked_at DESC
                LIMIT 64
                """
            ).fetchall()

            position_rows = conn.execute(
                """
                SELECT
                    p.*,
                    tp.state AS tp_intent_state,
                    active_i.state AS active_exit_intent_state,
                    active_i.created_at AS active_exit_intent_created_at,
                    active_i.updated_at AS active_exit_intent_updated_at,
                    active_i.reason_code AS active_exit_intent_reason_code
                FROM live_strategy_positions AS p
                LEFT JOIN live_strategy_intents AS tp
                    ON tp.intent_id = p.tp_intent_id
                LEFT JOIN live_strategy_intents AS active_i
                    ON active_i.intent_id = p.active_exit_intent_id
                WHERE p.state IN (
                    'OPEN',
                    'TP_OPEN',
                    'EXITING',
                    'EXIT_RECONCILIATION_REQUIRED',
                    'DUST'
                )
                ORDER BY p.created_at
                """
            ).fetchall()

        states = {
            str(row["key"]): str(row["value"])
            for row in state_rows
        }

        exposure = Decimal("0")
        positions_by_token: dict[
            str, list[dict[str, Any]]
        ] = {}

        for row in position_rows:
            position = row_to_dict(row) or {}

            token_id = str(
                position.get("token_id") or ""
            )

            if token_id:
                positions_by_token.setdefault(
                    token_id, []
                ).append(position)

            remaining = (
                decimal_value(
                    position.get("remaining_shares_text")
                )
                or Decimal("0")
            )
            acquired = (
                decimal_value(
                    position.get("acquired_shares_text")
                )
                or Decimal("0")
            )
            cost = (
                decimal_value(
                    position.get("cost_all_in_text")
                )
                or Decimal("0")
            )

            if remaining > 0 and acquired > 0:
                exposure += cost * remaining / acquired

        return {
            "pause_entries": (
                states.get("pause_entries", "true").lower() == "true"
            ),
            "kill_switch": (
                states.get("kill_switch", "true").lower() == "true"
            ),
            "canary_armed": (
                states.get("canary_armed", "false").lower() == "true"
            ),
            "canary_consumed": (
                states.get("canary_consumed", "false").lower() == "true"
            ),
            "reconciliation_readiness": states.get(
                "reconciliation_readiness",
                "NOT_READY",
            ),
            "locked_event_ids": {
                str(row["event_id"])
                for row in event_rows
            },
            "active_exposure": exposure,
            "positions_by_token": positions_by_token,
            "loaded_at": now_iso(),
        }

    PAUSE_STATE_KEYS = (
        "pause_entries", "pause_state", "pause_owner", "pause_cause",
        "pause_reason", "release_policy", "pause_generation",
        "pause_acquired_at", "pause_updated_at", "pause_eligible_since",
        "pause_last_recovery_attempt_at", "pause_last_release_at",
        "pause_last_release_reason", "pause_source_reconciliation_run_id",
        "pause_source_event_id", "pause_source_order_id",
        "pause_source_position_id", "pause_auto_recoverable",
        "recovery_financial_verified_generation", "recovery_blockers_json",
        "recovery_attempt_count", "operator_action_required",
        "operator_action_reason", "global_entry_halt_required",
        "global_entry_halt_reason", "incident_scope",
        "unknown_cause_first_seen_at", "unknown_cause_reason",
    )

    def pause_entries(self) -> bool:
        return self.base.get_state("pause_entries", "true").lower() == "true"

    @staticmethod
    def _state_map_on_connection(
        conn: sqlite3.Connection, keys: Iterable[str]
    ) -> dict[str, str]:
        key_list = tuple(keys)
        placeholders = ",".join("?" for _ in key_list)
        rows = conn.execute(
            f"SELECT key,value FROM live_system_state WHERE key IN ({placeholders})",
            key_list,
        ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def pause_record(self) -> dict[str, Any]:
        with self.base.connect() as conn:
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
        return {
            **state,
            "pause_entries": state.get("pause_entries", "true").lower() == "true",
            "pause_generation": int(state.get("pause_generation", "0") or 0),
        }

    def escalate_unknown_pause_if_expired(
        self,
        *,
        actor: str,
        timeout_seconds: float = UNKNOWN_OBSERVATION_WINDOW_SECONDS,
        now: datetime | None = None,
    ) -> bool:
        observed_now = now or datetime.now(timezone.utc)
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            reason = str(state.get("pause_cause") or "").upper()
            if (
                state.get("pause_entries", "false").lower() != "true"
                or not reason
                or is_known_reason(reason)
                or state.get("release_policy") == ReleasePolicy.MANUAL_ONLY
            ):
                conn.rollback()
                return False
            raw_first = (
                state.get("unknown_cause_first_seen_at")
                or state.get("pause_acquired_at")
            )
            try:
                first = datetime.fromisoformat(
                    str(raw_first).replace("Z", "+00:00")
                )
                if first.tzinfo is None:
                    first = first.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                first = observed_now
            if (observed_now - first).total_seconds() < float(timeout_seconds):
                conn.rollback()
                return False
            ts = observed_now.astimezone(timezone.utc).isoformat()
            generation = int(state.get("pause_generation", "0") or 0) + 1
            self.base.set_states_on_connection(conn, {
                "pause_state": PauseState.PAUSED_MANUAL_ONLY,
                "release_policy": ReleasePolicy.MANUAL_ONLY,
                "pause_generation": str(generation),
                "pause_updated_at": ts,
                "recovery_status": "MANUAL_ONLY",
                "recovery_last_action": "OPERATOR_REVIEW_UNKNOWN_CAUSE",
                "recovery_last_result": "UNKNOWN_CLASSIFICATION_TIMEOUT",
                "operator_action_required": "true",
                "operator_action_reason": reason,
                "global_entry_halt_required": "true",
                "global_entry_halt_reason": reason,
                "incident_scope": IncidentScope.UNKNOWN,
            }, actor)
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "unknown_cause_escalated", "blocked", reason,
                    json.dumps({
                        "generation": generation,
                        "incident_scope": IncidentScope.UNKNOWN,
                        "safety_tier": SafetyTier.GLOBAL_MANUAL_HARD_STOP,
                        "timeout_seconds": float(timeout_seconds),
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return True

    def reclassify_pause_as_scoped(
        self,
        *,
        actor: str,
        incident_scope: str,
        source_position_id: str | None,
        operator_action_required: bool,
        reason: str,
    ) -> bool:
        scope = str(incident_scope).upper()
        if scope not in {
            IncidentScope.POSITION,
            IncidentScope.TOKEN,
            IncidentScope.EVENT,
        }:
            raise ValueError("scope is not safely isolatable")
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            if state.get("pause_entries", "false").lower() != "true":
                conn.rollback()
                return False
            generation = int(state.get("pause_generation", "0") or 0) + 1
            self.base.set_states_on_connection(conn, {
                "pause_state": PauseState.PAUSED_RECOVERING,
                "pause_cause": "RECONCILIATION_GAP",
                "pause_reason": "RECONCILIATION_GAP",
                "release_policy": ReleasePolicy.AUTO_AFTER_REPAIR_AND_VERIFICATION,
                "pause_generation": str(generation),
                "pause_updated_at": ts,
                "pause_eligible_since": "",
                "pause_auto_recoverable": "false",
                "recovery_financial_verified_generation": "",
                "pause_source_position_id": str(source_position_id or ""),
                "recovery_status": "RECOVERING",
                "recovery_last_action": "SCOPED_REPAIR_VERIFY",
                "recovery_last_result": str(reason),
                "operator_action_required": (
                    "true" if operator_action_required else "false"
                ),
                "operator_action_reason": (
                    str(reason) if operator_action_required else ""
                ),
                "global_entry_halt_required": "false",
                "global_entry_halt_reason": "",
                "incident_scope": scope,
                "unknown_cause_first_seen_at": "",
                "unknown_cause_reason": "",
            }, actor)
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "pause_reclassified_scoped", "ok", reason,
                    json.dumps({
                        "generation": generation,
                        "incident_scope": scope,
                        "source_position_id": source_position_id,
                        "operator_action_required": operator_action_required,
                        "safety_tier": SafetyTier.SCOPED_QUARANTINE,
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return True

    def acquire_pause(
        self,
        *,
        actor: str,
        reason: str,
        owner: str | None = None,
        source_reconciliation_run_id: str | int | None = None,
        source_event_id: str | None = None,
        source_order_id: str | None = None,
        source_position_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        reason = str(reason or "UNKNOWN").upper()
        resolved_owner = (
            owner or ("OPERATOR" if actor == "operator" else "MACHINE")
        ).upper()
        policy = recovery_policy(reason)
        now = now_iso()

        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            previous = current.get("pause_entries", "true").lower() == "true"
            current_owner = current.get("pause_owner", "NONE").upper()
            current_reason = current.get(
                "pause_cause", current.get("pause_reason", "")
            ).upper()
            try:
                current_policy = ReleasePolicy(
                    current.get(
                        "release_policy",
                        recovery_policy(current_reason).release_policy,
                    )
                )
            except ValueError:
                current_policy = ReleasePolicy.MANUAL_ONLY
            current_generation = int(
                current.get("pause_generation", "0") or 0
            )
            recovery_attempts = int(
                current.get("recovery_attempt_count", "0") or 0
            )

            if previous:
                if (
                    current_owner in {"OPERATOR", "STARTUP"}
                    and resolved_owner not in {"OPERATOR", "STARTUP"}
                ):
                    conn.rollback()
                    return self.pause_record(), False
                if current_reason == reason and current_owner == resolved_owner:
                    conn.rollback()
                    return self.pause_record(), False

                rank = {
                    ReleasePolicy.AUTO_WHEN_CLEAN: 1,
                    ReleasePolicy.AUTO_AFTER_REPAIR_AND_VERIFICATION: 2,
                    ReleasePolicy.MANUAL_ONLY: 3,
                }
                if (
                    resolved_owner not in {"OPERATOR", "STARTUP"}
                    and rank[policy.release_policy] <= rank[current_policy]
                ):
                    conn.rollback()
                    return self.pause_record(), False

            generation = current_generation + 1
            pause_state = (
                PauseState.PAUSED_MANUAL_ONLY
                if policy.release_policy == ReleasePolicy.MANUAL_ONLY
                else PauseState.PAUSED_RECOVERING
            )
            values = {
                "pause_entries": "true",
                "pause_state": pause_state,
                "pause_owner": resolved_owner,
                "pause_cause": reason,
                "pause_reason": reason,
                "release_policy": policy.release_policy,
                "pause_generation": str(generation),
                "pause_acquired_at": now,
                "pause_updated_at": now,
                "pause_eligible_since": "",
                "pause_last_recovery_attempt_at": now,
                "recovery_attempt_count": str(recovery_attempts + 1),
                "pause_auto_recoverable": (
                    "true"
                    if policy.release_policy == ReleasePolicy.AUTO_WHEN_CLEAN
                    else "false"
                ),
                "recovery_financial_verified_generation": "",
                "pause_source_reconciliation_run_id": str(
                    source_reconciliation_run_id or ""
                ),
                "pause_source_event_id": str(source_event_id or ""),
                "pause_source_order_id": str(source_order_id or ""),
                "pause_source_position_id": str(source_position_id or ""),
                "recovery_status": (
                    "MANUAL_ONLY"
                    if policy.release_policy == ReleasePolicy.MANUAL_ONLY
                    else "RECOVERING"
                ),
                "recovery_stability_elapsed_ms": "0",
                "recovery_last_action": policy.remediation,
                "recovery_last_result": "PAUSE_ACQUIRED",
                "operator_action_required": (
                    "true"
                    if policy.safety_tier == SafetyTier.GLOBAL_MANUAL_HARD_STOP
                    else "false"
                ),
                "operator_action_reason": (
                    reason
                    if policy.safety_tier == SafetyTier.GLOBAL_MANUAL_HARD_STOP
                    else ""
                ),
                "global_entry_halt_required": "true",
                "global_entry_halt_reason": reason,
                "incident_scope": "UNKNOWN",
                "unknown_cause_first_seen_at": (
                    now if not is_known_reason(reason) else ""
                ),
                "unknown_cause_reason": (
                    reason if not is_known_reason(reason) else ""
                ),
            }
            self.base.set_states_on_connection(conn, values, actor)
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    now, actor, "pause_acquired", "ok", reason,
                    json.dumps(
                        {
                            "generation": generation,
                            "owner": resolved_owner,
                            "state": pause_state,
                            "classification": policy.classification,
                            "release_policy": policy.release_policy,
                            "remediation": policy.remediation,
                            "safety_tier": policy.safety_tier,
                            "incident_scope": "UNKNOWN",
                        },
                        sort_keys=True,
                    ),
                ),
            )
            conn.commit()

        self.timeline(
            severity="WARNING",
            category=(
                "OPERATOR"
                if resolved_owner in {"OPERATOR", "STARTUP"}
                else "SAFETY"
            ),
            component="recovery",
            source=actor,
            requested_action="PAUSE_ENTRIES",
            reason_code=reason,
            previous_state=str(previous).lower(),
            new_state=pause_state,
            result_status="ACQUIRED",
            parameters_json={
                "generation": generation,
                "classification": policy.classification,
                "release_policy": policy.release_policy,
                "required_evidence": policy.required_evidence,
                "remediation": policy.remediation,
                "safety_tier": policy.safety_tier,
                "incident_scope": "UNKNOWN",
            },
        )
        return self.pause_record(), True

    def promote_repairable_pause(
        self,
        *,
        actor: str,
        reconciliation_run_id: str | int,
        clean_finished_at: str,
    ) -> bool:
        # A known scoped quarantine remains visible to accounting/risk, but it
        # must not keep an otherwise repaired global pause latched forever.
        unresolved = bool(self.entry_blocking_intents())
        uncertain_exposure = any(
            str(position.get("state") or "").upper()
            == "EXIT_RECONCILIATION_REQUIRED"
            for position in self.entry_blocking_positions()
        )
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            generation = int(state.get("pause_generation", "0") or 0)
            acquired_at = state.get("pause_acquired_at", "")
            eligible = (
                state.get("pause_entries", "true").lower() == "true"
                and state.get("pause_owner", "").upper()
                in {"RECONCILIATION", "MACHINE"}
                and state.get("release_policy")
                == ReleasePolicy.AUTO_AFTER_REPAIR_AND_VERIFICATION
                and bool(clean_finished_at)
                and bool(acquired_at)
                and clean_finished_at > acquired_at
                and not unresolved
                and not uncertain_exposure
            )
            if not eligible:
                conn.rollback()
                return False
            self.base.set_states_on_connection(
                conn,
                {
                    "pause_auto_recoverable": "true",
                    "recovery_financial_verified_generation": str(generation),
                    "pause_source_reconciliation_run_id": str(
                        reconciliation_run_id
                    ),
                    "pause_updated_at": now_iso(),
                    "recovery_last_action": "RECONCILIATION_VERIFIED",
                    "recovery_last_result": "CLEAN",
                },
                actor,
            )
            conn.commit()
        self.timeline(
            severity="INFO",
            category="RECONCILIATION",
            component="recovery",
            source=actor,
            requested_action="PROMOTE_RECOVERY_ELIGIBILITY",
            reason_code="CLEAN_EVIDENCE_AFTER_PAUSE",
            result_status="ALLOWED",
            parameters_json={
                "generation": generation,
                "run_id": reconciliation_run_id,
                "finished_at": clean_finished_at,
            },
        )
        return True

    def reclassify_transient_reconciliation_failure(
        self,
        *,
        actor: str,
        reconciliation_run_id: str | int,
        clean_finished_at: str,
    ) -> bool:
        """Downgrade one proven response-shape false positive after clean truth."""
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            source_run_id = str(
                state.get("pause_source_reconciliation_run_id") or ""
            )
            source = conn.execute(
                "SELECT id,finished_at,status,error "
                "FROM live_reconciliation_runs WHERE id=?",
                (source_run_id,),
            ).fetchone() if source_run_id else None
            error = str(source["error"] or "") if source else ""
            normalized_error = error.lower()
            proven_transient_shape = (
                "unexpectedresponseerror" in normalized_error
                and "did not match expected shape" in normalized_error
            )
            eligible = (
                state.get("pause_entries", "false").lower() == "true"
                and state.get("pause_owner", "").upper()
                in {"RECONCILIATION", "MACHINE"}
                and state.get("pause_cause", "").upper()
                == "RECONCILIATION_FAILED"
                and source is not None
                and str(source["status"]) == "failed"
                and proven_transient_shape
                and bool(clean_finished_at)
                and bool(source["finished_at"])
                and clean_finished_at > str(source["finished_at"])
            )
            if not eligible:
                conn.rollback()
                return False
            generation = int(
                state.get("pause_generation", "0") or 0
            ) + 1
            self.base.set_states_on_connection(conn, {
                "pause_state": PauseState.PAUSED_RECOVERING,
                "pause_cause": "RECONCILIATION_TEMPORARY_ERROR",
                "pause_reason": "RECONCILIATION_TEMPORARY_ERROR",
                "release_policy": ReleasePolicy.AUTO_WHEN_CLEAN,
                "pause_generation": str(generation),
                "pause_updated_at": ts,
                "pause_eligible_since": "",
                "pause_auto_recoverable": "true",
                "pause_source_reconciliation_run_id": str(
                    reconciliation_run_id
                ),
                "recovery_status": "RECOVERING",
                "recovery_last_action": "RETRY_RECONCILIATION_WITH_BACKOFF",
                "recovery_last_result": "CLEAN_AFTER_TRANSIENT_SHAPE_ERROR",
                "operator_action_required": "false",
                "operator_action_reason": "",
                "global_entry_halt_required": "true",
                "global_entry_halt_reason": "RECONCILIATION_TEMPORARY_ERROR",
                "incident_scope": "GLOBAL",
            }, actor)
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor,
                    "reclassify_transient_reconciliation_failure", "ok",
                    "RECONCILIATION_TEMPORARY_ERROR",
                    json.dumps({
                        "failed_run_id": int(source["id"]),
                        "clean_run_id": str(reconciliation_run_id),
                        "failed_error": error[:500],
                        "generation": generation,
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return True

    def set_waiting_stability(
        self, *, expected_generation: int, eligible_since: str
    ) -> bool:
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            if (
                state.get("pause_entries", "true").lower() != "true"
                or int(state.get("pause_generation", "0") or 0)
                != expected_generation
            ):
                conn.rollback()
                return False
            already_waiting = (
                state.get("pause_state")
                == PauseState.PAUSED_WAITING_STABILITY
                and bool(state.get("pause_eligible_since"))
            )
            if already_waiting:
                conn.rollback()
                return True
            self.base.set_states_on_connection(
                conn,
                {
                    "pause_state": PauseState.PAUSED_WAITING_STABILITY,
                    "pause_eligible_since": eligible_since,
                    "pause_updated_at": now_iso(),
                    "recovery_status": "WAITING_STABILITY",
                    "recovery_stability_elapsed_ms": "0",
                },
                "pause_recovery",
            )
            conn.commit()
        self.timeline(
            severity="INFO",
            category="SAFETY",
            component="recovery",
            source="pause_recovery",
            requested_action="STABILITY_WINDOW_START",
            reason_code="ALL_RELEASE_GATES_CLEAN",
            result_status="STARTED",
            parameters_json={"generation": expected_generation},
        )
        return True

    def reset_stability(
        self, *, expected_generation: int, blockers: list[dict[str, Any]]
    ) -> bool:
        blockers_json = json.dumps(sanitize(blockers), sort_keys=True)
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            if (
                state.get("pause_entries", "true").lower() != "true"
                or int(state.get("pause_generation", "0") or 0)
                != expected_generation
            ):
                conn.rollback()
                return False
            was_waiting = (
                state.get("pause_state")
                == PauseState.PAUSED_WAITING_STABILITY
            )
            previous_blockers = state.get("recovery_blockers_json", "[]")
            target_state = (
                PauseState.PAUSED_MANUAL_ONLY
                if state.get("release_policy") == ReleasePolicy.MANUAL_ONLY
                else PauseState.PAUSED_RECOVERING
            )
            if (
                not was_waiting
                and previous_blockers == blockers_json
                and state.get("pause_state") == target_state
                and not state.get("pause_eligible_since")
            ):
                conn.rollback()
                return True
            values = {
                "pause_state": target_state,
                "pause_eligible_since": "",
                "pause_updated_at": now_iso(),
                "recovery_status": (
                    "MANUAL_ONLY"
                    if state.get("release_policy") == ReleasePolicy.MANUAL_ONLY
                    else "RECOVERING"
                ),
                "recovery_blockers_json": blockers_json,
                "recovery_stability_elapsed_ms": "0",
            }
            self.base.set_states_on_connection(
                conn, values, "pause_recovery"
            )
            conn.commit()
        if was_waiting or previous_blockers != blockers_json:
            self.timeline(
                severity="INFO",
                category="SAFETY",
                component="recovery",
                source="pause_recovery",
                requested_action=(
                    "STABILITY_WINDOW_RESET"
                    if was_waiting
                    else "RECOVERY_BLOCKERS_CHANGED"
                ),
                reason_code=(
                    str(blockers[0].get("code"))
                    if blockers
                    else "NO_BLOCKERS"
                ),
                result_status="BLOCKED" if blockers else "RESET",
                parameters_json={
                    "generation": expected_generation,
                    "blockers": blockers,
                },
            )
        return True

    def deescalate_pause_policy_cas(
        self,
        *,
        expected_generation: int,
        expected_cause: str,
        actor: str,
    ) -> bool:
        """Clear a stale MANUAL_ONLY stamp whose cause is provably resolved.

        The MANUAL_ONLY release policy is written once at acquire time and read
        back on every cycle, so it used to outlive the condition that produced
        it: a transient reconciliation error could hold entries down forever.

        This does NOT weaken release_pause_cas -- that guard stays intact. It
        de-escalates the stored policy back to AUTO_WHEN_CLEAN so the ordinary
        stability gates own the decision again. The caller must prove the cause
        is gone; only reconciliation-derived causes qualify.
        """
        if actor != "pause_recovery":
            return False
        cause = str(expected_cause or "").upper()
        if not cause.startswith("RECONCILIATION_"):
            return False
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            if (
                state.get("pause_entries", "true").lower() != "true"
                or int(state.get("pause_generation", "0") or 0)
                != expected_generation
                or state.get("release_policy") != ReleasePolicy.MANUAL_ONLY
                or str(state.get("pause_cause") or "").upper() != cause
            ):
                conn.rollback()
                return False
            self.base.set_states_on_connection(
                conn,
                {
                    "release_policy": ReleasePolicy.AUTO_WHEN_CLEAN,
                    "pause_auto_recoverable": "true",
                    "operator_action_required": "false",
                    "operator_action_reason": "",
                    "pause_updated_at": now_iso(),
                },
                actor,
            )
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    now_iso(), actor, "pause_policy_deescalated", "ok",
                    "AUTHORITATIVE_CONTRADICTION_RESOLVED",
                    json.dumps({
                        "pause_generation": expected_generation,
                        "cause": cause,
                        "from": str(ReleasePolicy.MANUAL_ONLY),
                        "to": str(ReleasePolicy.AUTO_WHEN_CLEAN),
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return True

    def release_pause_cas(
        self,
        *,
        expected_generation: int,
        expected_owner: str,
        actor: str,
        reason: str,
    ) -> bool:
        if actor not in {"operator", "pause_recovery"}:
            return False
        released_at = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = self._state_map_on_connection(conn, self.PAUSE_STATE_KEYS)
            if (
                state.get("pause_entries", "true").lower() != "true"
                or int(state.get("pause_generation", "0") or 0)
                != expected_generation
                or state.get("pause_owner", "NONE").upper()
                != expected_owner.upper()
                or (
                    actor == "pause_recovery"
                    and state.get("release_policy")
                    == ReleasePolicy.MANUAL_ONLY
                )
            ):
                conn.rollback()
                return False
            self.base.set_states_on_connection(
                conn,
                {
                    "pause_entries": "false",
                    "pause_state": PauseState.TRADING,
                    "pause_owner": "NONE",
                    "pause_cause": "",
                    "pause_reason": "",
                    "release_policy": ReleasePolicy.AUTO_WHEN_CLEAN,
                    "pause_auto_recoverable": "false",
                    "operator_action_required": "false",
                    "operator_action_reason": "",
                    "global_entry_halt_required": "false",
                    "global_entry_halt_reason": "",
                    "incident_scope": "NONE",
                    "unknown_cause_first_seen_at": "",
                    "unknown_cause_reason": "",
                    "pause_eligible_since": "",
                    "pause_updated_at": released_at,
                    "pause_last_release_at": released_at,
                    "pause_last_release_reason": reason,
                    "recovery_status": "HEALTHY",
                    "recovery_stability_elapsed_ms": "0",
                    "recovery_last_action": (
                        "AUTO_RESUME"
                        if actor == "pause_recovery"
                        else "MANUAL_RESUME"
                    ),
                    "recovery_last_result": "RELEASED",
                    "last_auto_recovery_at": (
                        released_at if actor == "pause_recovery" else ""
                    ),
                },
                actor,
            )
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    released_at, actor, "pause_released", "ok", reason,
                    json.dumps(
                        {
                            "generation": expected_generation,
                            "owner": expected_owner,
                            "mode": (
                                "AUTO"
                                if actor == "pause_recovery"
                                else "MANUAL"
                            ),
                        },
                        sort_keys=True,
                    ),
                ),
            )
            conn.commit()
        self.timeline(
            severity="INFO",
            category="SAFETY" if actor == "pause_recovery" else "OPERATOR",
            component="recovery",
            source=actor,
            requested_action="RESUME_ENTRIES",
            reason_code=reason,
            previous_state="true",
            new_state="false",
            result_status="RELEASED",
            parameters_json={"generation": expected_generation},
        )
        return True

    def set_pause_entries(
        self, paused: bool, actor: str, reason: str, *,
        owner: str | None = None, auto_recoverable: bool = False,
    ) -> bool:
        # Compatibility facade. Recovery policy, not the caller-provided
        # boolean, is the source of truth for automatic release.
        if paused:
            _record, changed = self.acquire_pause(
                actor=actor, reason=reason, owner=owner
            )
            return changed
        record = self.pause_record()
        return self.release_pause_cas(
            expected_generation=int(record["pause_generation"]),
            expected_owner=str(record.get("pause_owner") or "NONE"),
            actor=actor,
            reason=reason,
        )

    def entry_slot_status(self) -> dict[str, Any]:
        """Return the durable single-entry-slot blocker without mutating it."""
        with self.base.connect() as conn:
            unresolved = conn.execute(
                """
                SELECT intent_id,event_id,state
                FROM live_strategy_intents
                WHERE state NOT IN (
                    'FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED',
                    'REJECTED','FAILED','SETTLED','REDEEMED'
                )
                ORDER BY created_at
                LIMIT 1
                """
            ).fetchone()
            active_position = conn.execute(
                """
                SELECT position_id,event_id,state,closed_at,
                       remaining_shares_text,sellable_shares_text
                FROM live_strategy_positions
                WHERE state IN (
                    'OPEN','TP_OPEN','EXITING','EXIT_RECONCILIATION_REQUIRED'
                )
                   OR (state='DUST' AND closed_at IS NULL)
                ORDER BY created_at
                LIMIT 1
                """
            ).fetchone()
        blocker = unresolved if unresolved is not None else active_position
        if blocker is None:
            return {"available": True, "blocker_kind": None}
        blocker_kind = "INTENT" if unresolved is not None else "POSITION"
        return {
            "available": False,
            "blocker_kind": blocker_kind,
            "event_id": str(blocker["event_id"]),
            "state": str(blocker["state"]),
            "intent_id": (
                str(blocker["intent_id"]) if blocker_kind == "INTENT" else None
            ),
            "position_id": (
                str(blocker["position_id"]) if blocker_kind == "POSITION" else None
            ),
            "closed_at": (
                str(blocker["closed_at"])
                if blocker_kind == "POSITION" and blocker["closed_at"] else None
            ),
            "remaining_shares_text": (
                str(blocker["remaining_shares_text"])
                if blocker_kind == "POSITION" else None
            ),
            "sellable_shares_text": (
                str(blocker["sellable_shares_text"])
                if blocker_kind == "POSITION" else None
            ),
        }

    def reserve_event_entry(
        self,
        *,
        event_id: str,
        condition_id: str,
        token_id: str | None,
        side: str | None,
        simultaneous: bool,
        reason_code: str,
        consume_canary: bool = False,
        require_empty_slot: bool = False,
    ) -> dict[str, Any]:
        ts = now_iso()
        status = "SKIPPED_SIMULTANEOUS_TRIGGER" if simultaneous else "ENTRY_INTENT_RESERVED"
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            quarantine = conn.execute(
                "SELECT quarantine_id,incident_scope,reason_code FROM "
                "live_quarantines WHERE status='OPEN' AND "
                "((event_id IS NOT NULL AND event_id=?) OR "
                "(token_id IS NOT NULL AND token_id=?)) "
                "ORDER BY last_seen_at DESC LIMIT 1",
                (event_id, str(token_id or "")),
            ).fetchone()
            if quarantine is not None:
                conn.rollback()
                return {
                    "_blocked": True,
                    "reason": "SCOPED_QUARANTINE",
                    "quarantine_id": str(quarantine["quarantine_id"]),
                    "incident_scope": str(quarantine["incident_scope"]),
                    "reason_code": str(quarantine["reason_code"]),
                    "blocking_event_id": event_id,
                }
            existing = conn.execute(
                "SELECT * FROM live_event_states WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing is not None:
                if simultaneous and existing["status"] == "ENTRY_ZERO_FILL":
                    conn.execute(
                        """
                        UPDATE live_event_states
                        SET status='SKIPPED_SIMULTANEOUS_TRIGGER',locked_side=NULL,
                            locked_token_id=NULL,lock_reason=?,entry_intent_id=NULL,
                            locked_at=?,updated_at=?
                        WHERE event_id=?
                        """,
                        (reason_code, ts, ts, event_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM live_event_states WHERE event_id=?", (event_id,)
                    ).fetchone()
                    conn.commit()
                    return row_to_dict(row) or {}
                prior_non_zero_fill = conn.execute(
                    """
                    SELECT 1 FROM live_strategy_intents
                    WHERE event_id=? AND action='ENTRY' AND state!='ZERO_FILL'
                    LIMIT 1
                    """,
                    (event_id,),
                ).fetchone()
                positive_fill = conn.execute(
                    """
                    SELECT 1
                    FROM live_strategy_intents AS i
                    WHERE i.event_id=? AND i.action='ENTRY'
                      AND (
                        CAST(COALESCE(i.filled_shares_text,'0') AS REAL) > 0
                        OR EXISTS (
                          SELECT 1 FROM live_strategy_fills AS f
                          WHERE f.intent_id=i.intent_id
                            AND CAST(COALESCE(f.shares_text,'0') AS REAL) > 0
                        )
                      )
                    LIMIT 1
                    """,
                    (event_id,),
                ).fetchone()
                position = conn.execute(
                    "SELECT 1 FROM live_strategy_positions WHERE event_id=? LIMIT 1",
                    (event_id,),
                ).fetchone()
                if (
                    simultaneous
                    or existing["status"] != "ENTRY_ZERO_FILL"
                    or prior_non_zero_fill is not None
                    or positive_fill is not None
                    or position is not None
                ):
                    conn.rollback()
                    return {**(row_to_dict(existing) or {}), "_duplicate": True}
            attempt_number = int(conn.execute(
                "SELECT COUNT(*) FROM live_strategy_intents WHERE event_id=? AND action='ENTRY'",
                (event_id,),
            ).fetchone()[0]) + 1
            attempt_identity = (
                event_id if attempt_number == 1
                else f"{event_id}:attempt:{attempt_number}"
            )
            intent_id = stable_id("entry", attempt_identity)
            correlation_id = stable_id("correlation", attempt_identity)
            if require_empty_slot:
                unresolved = conn.execute(
                    "SELECT i.intent_id,i.event_id,i.state "
                    "FROM live_strategy_intents AS i "
                    "LEFT JOIN live_strategy_positions AS p "
                    "ON p.position_id=i.position_id "
                    "WHERE i.state NOT IN ('FILLED', 'PARTIAL_FINAL', 'ZERO_FILL', 'CANCELED', "
                    "'REJECTED', 'FAILED', 'SETTLED', 'REDEEMED') "
                    "AND COALESCE(p.state,'') != 'QUARANTINED' "
                    "AND NOT EXISTS (SELECT 1 FROM live_quarantines AS q "
                    "WHERE q.status='OPEN' AND ("
                    "(q.event_id IS NOT NULL AND q.event_id=i.event_id) OR "
                    "(q.token_id IS NOT NULL AND q.token_id=i.token_id))) "
                    "LIMIT 1"
                ).fetchone()
                active_position = conn.execute(
                    "SELECT position_id,event_id,state,closed_at,remaining_shares_text,"
                    "sellable_shares_text FROM live_strategy_positions "
                    "WHERE state IN ('OPEN', 'TP_OPEN', 'EXITING', "
                    "'EXIT_RECONCILIATION_REQUIRED') "
                    "OR (state='DUST' AND closed_at IS NULL) LIMIT 1"
                ).fetchone()
                if unresolved is not None or active_position is not None:
                    conn.rollback()
                    blocker = unresolved if unresolved is not None else active_position
                    blocker_kind = "INTENT" if unresolved is not None else "POSITION"
                    return {
                        "_blocked": True,
                        "reason": "ACTIVE_ENTRY_SLOT_OCCUPIED",
                        "blocker_kind": blocker_kind,
                        "blocking_intent_id": (
                            str(blocker["intent_id"])
                            if blocker_kind == "INTENT" else None
                        ),
                        "blocking_position_id": (
                            str(blocker["position_id"])
                            if blocker_kind == "POSITION" else None
                        ),
                        "blocking_event_id": str(blocker["event_id"]),
                        "blocking_state": str(blocker["state"]),
                        "blocking_closed_at": (
                            str(blocker["closed_at"])
                            if blocker_kind == "POSITION" and blocker["closed_at"]
                            else None
                        ),
                        "blocking_remaining_shares_text": (
                            str(blocker["remaining_shares_text"])
                            if blocker_kind == "POSITION" else None
                        ),
                        "blocking_sellable_shares_text": (
                            str(blocker["sellable_shares_text"])
                            if blocker_kind == "POSITION" else None
                        ),
                    }
            if consume_canary:
                state = {
                    row["key"]: row["value"]
                    for row in conn.execute(
                        "SELECT key,value FROM live_system_state WHERE key IN "
                        "('canary_armed','canary_consumed','kill_switch','pause_entries')"
                    ).fetchall()
                }
                if (
                    state.get("canary_armed") != "true"
                    or state.get("canary_consumed") == "true"
                    or state.get("kill_switch", "true") != "false"
                    or state.get("pause_entries", "true") != "false"
                ):
                    conn.rollback()
                    return {"_blocked": True, "reason": "CANARY_NOT_AVAILABLE"}
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO live_event_states(
                        event_id,condition_id,status,locked_side,locked_token_id,lock_reason,
                        entry_intent_id,locked_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event_id, condition_id, status, side, token_id, reason_code,
                        None if simultaneous else intent_id, ts, ts,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE live_event_states
                    SET condition_id=?,status=?,locked_side=?,locked_token_id=?,
                        lock_reason=?,entry_intent_id=?,locked_at=?,updated_at=?
                    WHERE event_id=?
                    """,
                    (
                        condition_id, status, side, token_id, reason_code,
                        intent_id, ts, ts, event_id,
                    ),
                )
            if not simultaneous:
                conn.execute(
                    """
                    INSERT INTO live_strategy_intents(
                        intent_id,correlation_id,event_id,condition_id,action,purpose,
                        token_id,side,state,order_type,requested_amount_text,requested_shares_text,
                        price_limit_text,max_spend_text,retry_count,reason_code,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,'FAK','3.8','5','0.76','5',?,?,?,?)
                    """,
                    (
                        intent_id, correlation_id, event_id, condition_id, "ENTRY", "ENTRY",
                        token_id, side, "RESERVED", attempt_number - 1, reason_code, ts, ts,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO live_strategy_deals(
                        deal_id,event_id,state,outcome,trigger_price_text,entry_intent_id,
                        created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        state='ENTRY_PENDING',outcome=excluded.outcome,
                        trigger_price_text=excluded.trigger_price_text,
                        entry_intent_id=excluded.entry_intent_id,
                        position_id=NULL,final_reason=NULL,opened_at=NULL,closed_at=NULL,
                        updated_at=excluded.updated_at
                    """,
                    (
                        stable_id("deal", event_id), event_id, "ENTRY_PENDING", side,
                        "0.74", intent_id, ts, ts,
                    ),
                )
            if consume_canary:
                for key, value in {
                    "pause_entries": "true",
                    "pause_owner": "MACHINE",
                    "pause_reason": "CANARY_CONSUMED",
                    "pause_auto_recoverable": "false",
                    "canary_armed": "false",
                    "canary_consumed": "true",
                }.items():
                    conn.execute(
                        "INSERT INTO live_system_state(key,value,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                        (key, value, ts),
                    )
            row = conn.execute(
                "SELECT * FROM live_event_states WHERE event_id = ?", (event_id,)
            ).fetchone()
            conn.commit()
        if not simultaneous:
            self._inflight_submission_intents.add(intent_id)
        return row_to_dict(row) or {}

    def consume_canary(self, actor: str = "strategy") -> None:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, value in {
                "pause_entries": "true",
                "pause_owner": "MACHINE",
                "pause_reason": "CANARY_CONSUMED",
                "pause_auto_recoverable": "false",
                "canary_armed": "false",
                "canary_consumed": "true",
            }.items():
                conn.execute(
                    """
                    INSERT INTO live_system_state(key,value,updated_at) VALUES(?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                    """,
                    (key, value, ts),
                )
            conn.commit()
        self.timeline(
            severity="WARNING", category="CANARY", component="strategy", source=actor,
            requested_action="AUTO_DISARM", reason_code="FIRST_ENTRY_INTENT_RESERVED",
            new_state="PAUSED_DISARMED", result_status="ACK",
        )

    def lock_event_skip(
        self, *, event_id: str, condition_id: str, reason_code: str
    ) -> dict[str, Any]:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM live_event_states WHERE event_id=?", (event_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO live_event_states(
                        event_id,condition_id,status,lock_reason,locked_at,updated_at
                    ) VALUES(?,?,'SKIPPED',?,?,?)
                    """,
                    (event_id, condition_id, reason_code, ts, ts),
                )
            row = conn.execute(
                "SELECT * FROM live_event_states WHERE event_id=?", (event_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(row) or {}

    def event_state(self, event_id: str) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_event_states WHERE event_id=?", (event_id,)
            ).fetchone()
        return row_to_dict(row)

    def update_intent(self, intent_id: str, **updates: Any) -> dict[str, Any]:
        allowed = {
            "position_id", "state", "requested_shares_text", "filled_shares_text",
            "average_price_text", "fee_text", "remaining_shares_text", "remote_order_id",
            "transaction_hash", "retry_count", "last_book_hash", "reason_code",
            "normalized_error", "submitted_at", "final_at",
        }
        clean = {key: value for key, value in updates.items() if key in allowed}
        clean["updated_at"] = now_iso()
        assignments = ", ".join(f"{key}=?" for key in clean)
        with self.base.connect() as conn:
            conn.execute(
                f"UPDATE live_strategy_intents SET {assignments} WHERE intent_id=?",
                (*clean.values(), intent_id),
            )
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            conn.commit()
        if row is None:
            raise KeyError(intent_id)
        result = row_to_dict(row) or {}
        state = str(result.get("state") or "").upper()
        if result.get("remote_order_id") or state not in {"RESERVED", "SUBMITTING"}:
            self._inflight_submission_intents.discard(intent_id)
        return result

    def intent_submission_inflight(self, intent_id: str) -> bool:
        return intent_id in self._inflight_submission_intents

    def intent(self, intent_id: str) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
        return row_to_dict(row)

    def add_fill(
        self,
        *,
        intent_id: str,
        remote_trade_id: str | None,
        shares: Decimal,
        price: Decimal,
        fee: Decimal,
        status: str,
        fee_verification_status: str = "UNKNOWN",
        fee_source: str | None = None,
        transaction_hash: str | None = None,
        matched_at: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> bool:
        fill_id = stable_id("fill", remote_trade_id or f"{intent_id}:{shares}:{price}:{matched_at}")
        ts = now_iso()
        try:
            with self.base.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO live_strategy_fills(
                        fill_id,intent_id,remote_trade_id,shares_text,price_text,fee_text,
                        fee_verification_status,fee_source,status,transaction_hash,matched_at,raw_json,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        fill_id, intent_id, remote_trade_id, canonical_decimal(shares),
                        canonical_decimal(price), canonical_decimal(fee),
                        fee_verification_status, fee_source, status, transaction_hash, matched_at, json.dumps(sanitize(raw or {}), sort_keys=True),
                        ts, ts,
                    ),
                )
                conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def fill_summary(self, intent_id: str) -> dict[str, Decimal]:
        """Return a deterministic aggregate of deduplicated durable fills."""
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT remote_trade_id,shares_text,price_text,fee_text,"
                "fee_source,transaction_hash FROM live_strategy_fills "
                "WHERE intent_id=? ORDER BY created_at,fill_id",
                (intent_id,),
            ).fetchall()
        authoritative_duplicates = {
            (
                str(row["transaction_hash"] or ""),
                str(row["shares_text"]),
                str(row["price_text"]),
            )
            for row in rows
            if str(row["fee_source"] or "")
            != "authoritative_matched_order_attempt"
        }
        shares = Decimal("0")
        notional = Decimal("0")
        fees = Decimal("0")
        for row in rows:
            identity = (
                str(row["transaction_hash"] or ""),
                str(row["shares_text"]),
                str(row["price_text"]),
            )
            if (
                str(row["fee_source"] or "")
                == "authoritative_matched_order_attempt"
                and identity[0]
                and identity in authoritative_duplicates
            ):
                continue
            fill_shares = decimal_value(row["shares_text"]) or Decimal("0")
            fill_price = decimal_value(row["price_text"]) or Decimal("0")
            shares += fill_shares
            notional += fill_shares * fill_price
            fees += decimal_value(row["fee_text"]) or Decimal("0")
        return {
            "shares": shares,
            "notional": notional,
            "fees": fees,
            "average_price": notional / shares if shares > 0 else Decimal("0"),
        }

    def open_position(
        self,
        *,
        event_id: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        shares: Decimal,
        average_price: Decimal,
        cost_all_in: Decimal,
        fees: Decimal,
        sellable_shares: Decimal | None = None,
        min_sellable: Decimal = Decimal("0"),
        entry_intent_id: str | None = None,
    ) -> dict[str, Any]:
        position_id = stable_id("position", event_id)
        deal_id = stable_id("deal", event_id)
        sellable = shares if sellable_shares is None else sellable_shares
        is_dust = shares > 0 and min_sellable > 0 and shares < min_sellable
        if is_dust:
            sellable = Decimal("0")
        position_state = "DUST" if is_dust else "OPEN"
        dust = shares if is_dust else Decimal("0")
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if entry_intent_id is None:
                event_row = conn.execute(
                    "SELECT entry_intent_id FROM live_event_states WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                entry_intent_id = (
                    str(event_row["entry_intent_id"])
                    if event_row is not None and event_row["entry_intent_id"]
                    else None
                )
            if not entry_intent_id:
                conn.rollback()
                raise RuntimeError(f"missing entry intent for event {event_id}")
            conn.execute(
                """
                INSERT INTO live_strategy_positions(
                    position_id,event_id,condition_id,token_id,outcome,state,
                    acquired_shares_text,remaining_shares_text,sellable_shares_text,
                    dust_shares_text,average_entry_price_text,cost_all_in_text,entry_fees_text,
                    created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(position_id) DO UPDATE SET
                    remaining_shares_text=excluded.remaining_shares_text,
                    sellable_shares_text=excluded.sellable_shares_text,
                    average_entry_price_text=excluded.average_entry_price_text,
                    cost_all_in_text=excluded.cost_all_in_text,
                    entry_fees_text=excluded.entry_fees_text,
                    dust_shares_text=excluded.dust_shares_text,
                    state=excluded.state,updated_at=excluded.updated_at
                """,
                (
                    position_id, event_id, condition_id, token_id, outcome, position_state,
                    canonical_decimal(shares), canonical_decimal(shares),
                    canonical_decimal(sellable), canonical_decimal(dust),
                    canonical_decimal(average_price), canonical_decimal(cost_all_in),
                    canonical_decimal(fees), ts, ts,
                ),
            )
            conn.execute(
                """
                UPDATE live_strategy_intents
                SET position_id=?,state='FILLED',filled_shares_text=?,
                    average_price_text=?,fee_text=?,remaining_shares_text='0',
                    final_at=?,updated_at=?
                WHERE intent_id=?
                """,
                (
                    position_id, canonical_decimal(shares), canonical_decimal(average_price),
                    canonical_decimal(fees), ts, ts, entry_intent_id,
                ),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals SET
                    position_id=?,state=?,outcome=?,opened_at=?,updated_at=?
                WHERE deal_id=?
                """,
                (position_id, position_state, outcome, ts, ts, deal_id),
            )
            conn.execute(
                """
                UPDATE live_event_states SET status=?,updated_at=?
                WHERE event_id=?
                """,
                (position_state, ts, event_id),
            )
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(row) or {}

    def mark_zero_fill(
        self, event_id: str, reason: str, *, intent_id: str | None = None
    ) -> None:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if intent_id is None:
                event_row = conn.execute(
                    "SELECT entry_intent_id FROM live_event_states WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                intent_id = (
                    str(event_row["entry_intent_id"])
                    if event_row is not None and event_row["entry_intent_id"]
                    else None
                )
            intent = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=? AND event_id=?",
                (intent_id, event_id),
            ).fetchone()
            if intent is None:
                conn.rollback()
                raise KeyError(intent_id)
            fill_total = conn.execute(
                """
                SELECT COALESCE(SUM(CAST(shares_text AS REAL)),0)
                FROM live_strategy_fills WHERE intent_id=?
                """,
                (intent_id,),
            ).fetchone()[0]
            if (
                (decimal_value(intent["filled_shares_text"]) or Decimal("0")) > 0
                or float(fill_total or 0) > 0
            ):
                conn.rollback()
                raise RuntimeError("positive fill cannot be finalized as ZERO_FILL")
            conn.execute(
                """
                UPDATE live_strategy_intents
                SET state='ZERO_FILL',reason_code=?,final_at=?,updated_at=?
                WHERE intent_id=?
                """,
                (reason, ts, ts, intent_id),
            )
            conn.execute(
                "UPDATE live_event_states SET status='ENTRY_ZERO_FILL',updated_at=? WHERE event_id=?",
                (ts, event_id),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals SET state='CLOSED',final_reason=?,
                    closed_at=?,updated_at=? WHERE event_id=?
                """,
                (reason, ts, ts, event_id),
            )
            conn.commit()

    def _positions_in_states(
        self, states: Iterable[str], token_id: str | None = None
    ) -> list[dict[str, Any]]:
        state_list = tuple(sorted({str(state).upper() for state in states}))
        placeholders = ",".join("?" for _ in state_list)
        query = (
            "SELECT * FROM live_strategy_positions "
            f"WHERE state IN ({placeholders})"
        )
        params: tuple[Any, ...] = state_list
        if token_id is not None:
            query += " AND token_id=?"
            params = (*params, str(token_id))
        query += " ORDER BY created_at"
        with self.base.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def risk_managed_positions(
        self, token_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self._positions_in_states(
            {*OPEN_POSITION_STATES, "QUARANTINED"}, token_id
        )

    def reconciliation_positions(
        self, token_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self.risk_managed_positions(token_id)

    def entry_blocking_positions(
        self, token_id: str | None = None
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT * FROM live_strategy_positions WHERE "
            "(state IN ('OPEN','TP_OPEN','EXITING',"
            "'EXIT_RECONCILIATION_REQUIRED') "
            "OR (state='DUST' AND closed_at IS NULL))"
        )
        params: tuple[Any, ...] = ()
        if token_id is not None:
            query += " AND token_id=?"
            params = (str(token_id),)
        query += " ORDER BY created_at"
        with self.base.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def fast_reconciliation_positions(self) -> list[dict[str, Any]]:
        return self.entry_blocking_positions()

    def quarantined_positions(self) -> list[dict[str, Any]]:
        return self._positions_in_states({"QUARANTINED"})

    def active_positions(self, token_id: str | None = None) -> list[dict[str, Any]]:
        """Actionable positions; terminal DUST remains in risk-managed history."""
        rows = [
            *self.entry_blocking_positions(token_id),
            *self.quarantined_positions(),
        ]
        if token_id is not None:
            rows = [
                row for row in rows
                if str(row.get("token_id") or "") == str(token_id)
            ]
        return sorted(rows, key=lambda row: str(row.get("created_at") or ""))

    def quarantine_records(
        self, *, status: str = "OPEN", limit: int = 200
    ) -> list[dict[str, Any]]:
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_quarantines WHERE status=? "
                "ORDER BY last_seen_at DESC LIMIT ?",
                (str(status).upper(), max(1, min(int(limit), 1000))),
            ).fetchall()
        result = []
        for row in rows:
            item = row_to_dict(row) or {}
            try:
                item["evidence"] = json.loads(item.get("evidence_json") or "{}")
            except (TypeError, ValueError):
                item["evidence"] = {}
            result.append(item)
        return result

    def _refresh_incident_state_on_connection(
        self, conn: sqlite3.Connection, actor: str
    ) -> None:
        open_rows = conn.execute(
            "SELECT * FROM live_quarantines WHERE status='OPEN' "
            "ORDER BY last_seen_at DESC"
        ).fetchall()
        operator_rows = [row for row in open_rows if row["operator_action_required"]]
        global_rows = [row for row in open_rows if row["global_entry_halt_required"]]
        state = self._state_map_on_connection(
            conn, ("kill_switch", "pause_cause")
        )
        hard_stop_reason = ""
        if state.get("kill_switch", "false").lower() == "true":
            hard_stop_reason = "KILL_SWITCH_ACTIVE"
        elif state.get("pause_cause", "").upper() in GLOBAL_HARD_STOP_REASONS:
            hard_stop_reason = state.get("pause_cause", "").upper()
        latest = open_rows[0] if open_rows else None
        operator = operator_rows[0] if operator_rows else None
        global_incident = global_rows[0] if global_rows else None
        self.base.set_states_on_connection(conn, {
            "operator_action_required": "true" if operator else "false",
            "operator_action_reason": (
                str(operator["reason_code"]) if operator else ""
            ),
            "global_entry_halt_required": (
                "true" if hard_stop_reason or global_incident else "false"
            ),
            "global_entry_halt_reason": (
                hard_stop_reason
                or (str(global_incident["reason_code"]) if global_incident else "")
            ),
            "incident_scope": (
                str(latest["incident_scope"]) if latest else "UNKNOWN"
            ),
            "quarantined_positions_count": str(len({
                str(row["position_id"])
                for row in open_rows if row["position_id"]
            })),
            "quarantine_last_at": (
                str(latest["last_seen_at"]) if latest else ""
            ),
        }, actor)

    def quarantine_incident(
        self,
        *,
        incident_scope: str,
        entity_type: str,
        entity_id: str,
        reason_code: str,
        evidence: dict[str, Any],
        actor: str,
        position_id: str | None = None,
        token_id: str | None = None,
        event_id: str | None = None,
        condition_id: str | None = None,
        operator_action_required: bool = True,
    ) -> dict[str, Any]:
        scope = str(incident_scope or IncidentScope.UNKNOWN).upper()
        if scope not in {item.value for item in IncidentScope}:
            raise ValueError(f"invalid incident scope: {scope}")
        scoped = scope in {
            IncidentScope.POSITION,
            IncidentScope.TOKEN,
            IncidentScope.EVENT,
        }
        ts = now_iso()
        safe_evidence = sanitize(evidence)
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            position = None
            before_state = None
            if position_id:
                position = conn.execute(
                    "SELECT * FROM live_strategy_positions WHERE position_id=?",
                    (str(position_id),),
                ).fetchone()
                if position is None:
                    conn.rollback()
                    raise KeyError(position_id)
                before_state = str(position["state"])
            existing = conn.execute(
                "SELECT * FROM live_quarantines WHERE incident_scope=? "
                "AND entity_type=? AND entity_id=? AND reason_code=? "
                "AND status='OPEN'",
                (scope, str(entity_type).upper(), str(entity_id), str(reason_code).upper()),
            ).fetchone()
            if existing is None:
                quarantine_id = stable_id(
                    "quarantine",
                    f"{scope}:{entity_type}:{entity_id}:{reason_code}:{ts}",
                )
                conn.execute(
                    "INSERT INTO live_quarantines "
                    "(quarantine_id,incident_scope,entity_type,entity_id,"
                    "position_id,token_id,event_id,condition_id,reason_code,status,"
                    "operator_action_required,global_entry_halt_required,before_state,"
                    "evidence_json,first_seen_at,last_seen_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?)",
                    (
                        quarantine_id, scope, str(entity_type).upper(), str(entity_id),
                        position_id, token_id, event_id, condition_id,
                        str(reason_code).upper(),
                        1 if operator_action_required else 0,
                        0 if scoped else 1,
                        before_state,
                        json.dumps(safe_evidence, sort_keys=True, separators=(",", ":")),
                        ts, ts,
                    ),
                )
            else:
                quarantine_id = str(existing["quarantine_id"])
                before_state = str(existing["before_state"] or before_state or "")
                conn.execute(
                    "UPDATE live_quarantines SET evidence_json=?,last_seen_at=?,"
                    "occurrence_count=occurrence_count+1,"
                    "operator_action_required=MAX(operator_action_required,?) "
                    "WHERE quarantine_id=?",
                    (
                        json.dumps(safe_evidence, sort_keys=True, separators=(",", ":")),
                        ts, 1 if operator_action_required else 0, quarantine_id,
                    ),
                )
            if position is not None:
                conn.execute(
                    "UPDATE live_strategy_positions SET state='QUARANTINED',"
                    "updated_at=? WHERE position_id=?",
                    (ts, str(position_id)),
                )
                conn.execute(
                    "UPDATE live_event_states SET status='QUARANTINED',updated_at=? "
                    "WHERE event_id=?",
                    (ts, str(position["event_id"])),
                )
            self._refresh_incident_state_on_connection(conn, actor)
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "incident_quarantined", "ok",
                    str(reason_code).upper(),
                    json.dumps(sanitize({
                        "quarantine_id": quarantine_id,
                        "scope": scope,
                        "entity_type": entity_type,
                        "entity_id": entity_id,
                        "position_id": position_id,
                        "before_state": before_state,
                        "global_entry_halt_required": not scoped,
                        "evidence": safe_evidence,
                    }), sort_keys=True),
                ),
            )
            row = conn.execute(
                "SELECT * FROM live_quarantines WHERE quarantine_id=?",
                (quarantine_id,),
            ).fetchone()
            conn.commit()
        return row_to_dict(row) or {}

    def quarantine_position(
        self,
        position_id: str,
        *,
        reason_code: str,
        evidence: dict[str, Any],
        actor: str,
        operator_action_required: bool = True,
    ) -> dict[str, Any]:
        with self.base.connect() as conn:
            position = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (str(position_id),),
            ).fetchone()
        if position is None:
            raise KeyError(position_id)
        return self.quarantine_incident(
            incident_scope=IncidentScope.POSITION,
            entity_type="POSITION",
            entity_id=str(position_id),
            reason_code=reason_code,
            evidence=evidence,
            actor=actor,
            position_id=str(position_id),
            token_id=str(position["token_id"]),
            event_id=str(position["event_id"]),
            condition_id=str(position["condition_id"]),
            operator_action_required=operator_action_required,
        )

    def open_quarantine_for_position(
        self, position_id: str
    ) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_quarantines WHERE position_id=? "
                "AND status='OPEN' ORDER BY last_seen_at DESC LIMIT 1",
                (str(position_id),),
            ).fetchone()
        item = row_to_dict(row)
        if not item:
            return None
        try:
            item["evidence"] = json.loads(item.get("evidence_json") or "{}")
        except (TypeError, ValueError):
            item["evidence"] = {}
        return item

    def resolve_position_quarantine(
        self,
        position_id: str,
        *,
        actor: str,
        reason: str,
    ) -> int:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE live_quarantines SET status='RESOLVED',resolved_at=?,"
                "resolution_reason=?,last_seen_at=? "
                "WHERE position_id=? AND status='OPEN'",
                (ts, str(reason), ts, str(position_id)),
            )
            resolved = int(cursor.rowcount)
            self._refresh_incident_state_on_connection(conn, actor)
            if resolved:
                conn.execute(
                    "INSERT INTO live_audit_log "
                    "(occurred_at,actor,action,status,reason,details_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        ts, actor, "incident_quarantine_resolved", "ok", reason,
                        json.dumps({"position_id": position_id, "resolved": resolved}),
                    ),
                )
            conn.commit()
        return resolved

    def is_quarantined(
        self, *, event_id: str | None = None, token_id: str | None = None
    ) -> bool:
        clauses = []
        params: list[str] = []
        if event_id:
            clauses.append("event_id=?")
            params.append(str(event_id))
        if token_id:
            clauses.append("token_id=?")
            params.append(str(token_id))
        if not clauses:
            return False
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM live_quarantines WHERE status='OPEN' AND ("
                + " OR ".join(clauses) + ") LIMIT 1",
                tuple(params),
            ).fetchone()
        return row is not None

    def settled_cash_flow_between(self, start_iso: str, end_iso: str) -> dict[str, Any]:
        """Cash flow of positions opened in [start, end) whose result is known
        (a held position whose 5-minute market already ended but has no
        recorded result yet counts as a loss until the result arrives).

        Per position, from its own fills: sells - buys - fees, plus $1 per
        share still held when its market resolved for the token bought.
        A position counts once its market is resolved or nothing is left
        (fully sold). realized_pnl_text is not used.
        """
        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT p.position_id, p.token_id, p.state, p.event_id,
                       p.remaining_shares_text,
                       m.market_resolved, m.winning_asset_id,
                       i.action, f.shares_text, f.price_text, f.fee_text
                FROM live_strategy_positions p
                LEFT JOIN live_markets m ON m.condition_id = p.condition_id
                JOIN live_strategy_intents i ON i.position_id = p.position_id
                JOIN live_strategy_fills f ON f.intent_id = i.intent_id
                WHERE p.created_at >= ? AND p.created_at < ?
                  AND COALESCE(f.status, '') <> 'FAILED'
                """,
                (start_iso, end_iso),
            ).fetchall()
        positions: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = positions.setdefault(str(row["position_id"]), {
                "token_id": str(row["token_id"] or ""),
                "event_id": str(row["event_id"] or ""),
                "state": str(row["state"] or "").upper(),
                "remaining": decimal_value(row["remaining_shares_text"]) or Decimal("0"),
                "resolved": bool(row["market_resolved"]),
                "winner": str(row["winning_asset_id"] or ""),
                "bought": Decimal("0"), "sold": Decimal("0"), "cash": Decimal("0"),
            })
            shares = decimal_value(row["shares_text"]) or Decimal("0")
            price = decimal_value(row["price_text"]) or Decimal("0")
            fee = decimal_value(row["fee_text"]) or Decimal("0")
            if str(row["action"] or "").upper() == "ENTRY":
                item["bought"] += shares
                item["cash"] -= shares * price + fee
            else:
                item["sold"] += shares
                item["cash"] += shares * price - fee
        cash_flow = Decimal("0")
        wins = losses = settled = 0
        for item in positions.values():
            held = max(Decimal("0"), item["bought"] - item["sold"])
            resolved = item["resolved"] and bool(item["winner"])
            if resolved:
                if item["winner"] == item["token_id"]:
                    item["cash"] += held
            elif item["state"] == "RESOLVED_LOSER":
                resolved = True
            elif held > Decimal("0.01"):
                if not _event_has_ended(item["event_id"]):
                    continue  # still open: result not known yet
                # Market ended, official result not recorded yet: count it as
                # a loss (no payout) until it is, so the cap is never late.
            settled += 1
            cash_flow += item["cash"]
            if item["cash"] > 0:
                wins += 1
            elif item["cash"] < 0:
                losses += 1
        return {
            "cash_flow_usd": cash_flow,
            "settled_trades": settled,
            "winning_trades": wins,
            "losing_trades": losses,
        }

    def exposure(self) -> Decimal:
        total = Decimal("0")
        for position in self.active_positions():
            remaining = decimal_value(position["remaining_shares_text"]) or Decimal("0")
            acquired = decimal_value(position["acquired_shares_text"]) or Decimal("0")
            cost = decimal_value(position["cost_all_in_text"]) or Decimal("0")
            if remaining > 0 and acquired > 0:
                total += cost * remaining / acquired
        return total

    def latch_stop_exit(
        self,
        position_id: str,
        *,
        busy_timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Durably latch the one-way 0.66 exit before any remote action."""
        ts = now_iso()
        with self.base.connect(timeout_seconds=busy_timeout_seconds) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
            if current is None:
                conn.rollback()
                raise KeyError(position_id)

            remaining = (
                decimal_value(current["remaining_shares_text"])
                or Decimal("0")
            )
            prior_stage = int(current["stop_stage"] or 0)
            newly_latched = prior_stage < 1 and remaining > 0

            if remaining > 0:
                conn.execute(
                    """
                    UPDATE live_strategy_positions
                    SET stop_stage=MAX(stop_stage,1),
                        state=CASE
                            WHEN state='EXIT_RECONCILIATION_REQUIRED'
                                THEN state
                            ELSE 'EXITING'
                        END,
                        updated_at=?
                    WHERE position_id=?
                    """,
                    (ts, position_id),
                )
                conn.execute(
                    """
                    UPDATE live_event_states
                    SET status='EXITING',updated_at=?
                    WHERE event_id=?
                    """,
                    (ts, current["event_id"]),
                )

            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
            conn.commit()

        return {
            **(row_to_dict(updated) or {}),
            "_newly_latched": newly_latched,
        }

    def return_split_position_to_hold(self, position_id: str) -> bool:
        """Split mode: the managed slice is gone, the rest is held.

        Clears the one-way STOP latch and puts the position (and its event)
        back to OPEN, the state every hold-to-resolution position resolves
        from. Guarded: only while no exit / TP order is in flight.
        """
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
            tp_live = False
            if current is not None and current["tp_intent_id"]:
                tp_row = conn.execute(
                    "SELECT state FROM live_strategy_intents WHERE intent_id=?",
                    (current["tp_intent_id"],),
                ).fetchone()
                tp_live = tp_row is not None and str(
                    tp_row["state"] or ""
                ).upper() not in FINAL_INTENT_STATES
            if (
                current is None
                or (decimal_value(current["remaining_shares_text"]) or Decimal("0")) <= 0
                or current["active_exit_intent_id"]
                or tp_live
                or str(current["state"] or "").upper()
                not in {"EXITING", "TP_OPEN", "OPEN"}
            ):
                conn.rollback()
                return False
            conn.execute(
                """
                UPDATE live_strategy_positions
                SET state='OPEN',stop_stage=0,exit_obligation_reason=NULL,
                    tp_intent_id=NULL,updated_at=?
                WHERE position_id=?
                """,
                (ts, position_id),
            )
            conn.execute(
                """
                UPDATE live_event_states SET status='OPEN',updated_at=?
                WHERE event_id=? AND status IN ('EXITING','TP_OPEN')
                """,
                (ts, current["event_id"]),
            )
            conn.commit()
        return True

    def latch_invalid_entry_exit(
        self,
        position_id: str,
        *,
        reason: str = "EMERGENCY_INVALID_ENTRY",
    ) -> dict[str, Any]:
        """Durably latch an aggressive liquidation for a fill that broke entry
        policy (e.g. signal 0.74 -> fill 0.36). Reuses the latched-stop
        machinery: sets stop_stage>=1 and an exit obligation that the strategy
        drives at the emergency floor immediately, without waiting for the
        0.66 STOP threshold.
        """
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
            if current is None:
                conn.rollback()
                raise KeyError(position_id)
            remaining = (
                decimal_value(current["remaining_shares_text"]) or Decimal("0")
            )
            prior_stage = int(current["stop_stage"] or 0)
            newly_latched = (
                prior_stage < 1
                or str(current["entry_policy_status"] or "VALID") != "OUTSIDE_POLICY"
            ) and remaining > 0
            if remaining > 0:
                conn.execute(
                    """
                    UPDATE live_strategy_positions
                    SET stop_stage=MAX(stop_stage,1),
                        entry_policy_status='OUTSIDE_POLICY',
                        exit_obligation_reason=?,
                        state=CASE
                            WHEN state='EXIT_RECONCILIATION_REQUIRED'
                                THEN state
                            ELSE 'EXITING'
                        END,
                        updated_at=?
                    WHERE position_id=?
                    """,
                    (reason, ts, position_id),
                )
                conn.execute(
                    "UPDATE live_event_states SET status='EXITING',updated_at=? "
                    "WHERE event_id=?",
                    (ts, current["event_id"]),
                )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (position_id,),
            ).fetchone()
            conn.commit()
        return {
            **(row_to_dict(updated) or {}),
            "_newly_latched": newly_latched,
        }

    _ENTRY_AUDIT_FIELDS = {
        "signal_price_text", "signal_observed_at",
        "signal_exchange_timestamp_ms", "signal_book_generation",
        "signal_book_hash", "signal_market_age_ms", "revalidation_result",
        "revalidation_ask_text", "revalidation_age_ms",
        "revalidation_generation", "signal_age_ms", "submitted_at",
        "clob_status", "fill_price_text", "fill_shares_text",
        "signal_to_fill_ms", "fill_deviation_text", "entry_validity",
        "hot_state_published_at", "first_exit_evaluation_at",
        # Entry-liquidity instrumentation (async drain task only).
        "signal_best_bid_text", "signal_best_bid_size_text",
        "signal_best_ask_text", "signal_spread_text",
        "reval_best_bid_text", "reval_best_bid_size_text",
        "reval_best_ask_text", "reval_spread_text", "reval_book_age_ms",
        "reval_book_generation", "reval_book_hash",
        "submit_best_bid_text", "submit_best_bid_size_text",
        "submit_best_ask_text", "submit_spread_text", "submit_book_age_ms",
        "submit_book_generation", "submit_book_hash",
        "fill_best_bid_text", "fill_book_age_ms",
        "entry_liquidity_captured_at", "entry_liquidity_phase_primary",
        "liquidity_bucket_levels_text", "liquidity_buffer_multiples_text",
        "depth_at_066_text", "depth_at_060_text", "depth_at_055_text",
        "depth_at_046_text", "sim_exit_shares_text", "sim_exit_vwap_text",
        "sim_exit_method", "sim_exit_fillable_shares_text",
        "sim_exit_worst_price_text", "sim_exit_slippage_text",
        "sim_exit_buffers_json", "entry_liquidity_deep_capture",
        "entry_liquidity_evidence_quality",
        "full_ladder_captured_synchronously",
    }

    _ENTRY_BOOK_SNAPSHOT_FIELDS = {
        "event_id", "materialized_at", "book_source", "book_generation",
        "book_update_number", "book_message_hash", "exchange_timestamp_ms",
        "exchange_age_ms", "receive_latency_ms", "best_bid_text",
        "best_ask_text", "best_bid_size_text", "bids_json", "asks_json",
        "level_count", "truncated", "cumulative_depth_json", "sim_exit_json",
        "full_ladder_captured_synchronously",
    }

    def record_entry_audit(
        self,
        intent_id: str,
        *,
        event_id: str,
        condition_id: str | None = None,
        token_id: str | None = None,
        side: str | None = None,
        **fields: Any,
    ) -> None:
        """Create or refresh the per-entry decision/execution audit row."""
        payload = {
            key: fields[key]
            for key in fields
            if key in self._ENTRY_AUDIT_FIELDS
        }
        ts = now_iso()
        columns = ["intent_id", "event_id", "condition_id", "token_id", "side",
                   "created_at", "updated_at", *payload.keys()]
        values = [intent_id, event_id, condition_id, token_id, side, ts, ts,
                  *payload.values()]
        updates = ",".join(f"{key}=excluded.{key}" for key in payload)
        set_clause = f"updated_at=excluded.updated_at,{updates}" if updates else "updated_at=excluded.updated_at"
        placeholders = ",".join("?" for _ in columns)
        with self.base.connect() as conn:
            conn.execute(
                f"""
                INSERT INTO live_strategy_entry_audit({",".join(columns)})
                VALUES({placeholders})
                ON CONFLICT(intent_id) DO UPDATE SET {set_clause}
                """,
                values,
            )
            conn.commit()

    def entry_audit(self, intent_id: str) -> dict[str, Any] | None:
        if not intent_id:
            return None
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_strategy_entry_audit WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        return row_to_dict(row) if row is not None else None

    def record_entry_book_snapshot(
        self,
        snapshot_id: str,
        *,
        entry_intent_id: str,
        phase: str,
        captured_at: str,
        **fields: Any,
    ) -> None:
        payload = {
            key: fields[key]
            for key in fields
            if key in self._ENTRY_BOOK_SNAPSHOT_FIELDS
        }
        columns = [
            "snapshot_id", "entry_intent_id", "phase", "captured_at",
            "created_at", *payload.keys(),
        ]
        values = [
            snapshot_id, entry_intent_id, phase, captured_at,
            now_iso(), *payload.values(),
        ]
        placeholders = ",".join("?" for _ in columns)
        with self.base.connect() as conn:
            conn.execute(
                f"""
                INSERT OR IGNORE INTO live_strategy_entry_book_snapshots(
                    {",".join(columns)}
                ) VALUES({placeholders})
                """,
                values,
            )
            conn.commit()

    def entry_book_snapshots(
        self, entry_intent_id: str
    ) -> list[dict[str, Any]]:
        if not entry_intent_id:
            return []
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_strategy_entry_book_snapshots "
                "WHERE entry_intent_id=? ORDER BY captured_at",
                (entry_intent_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------ #
    # Stop-loss exit forensics. Written exclusively by the async exit-
    # evidence drain task (never on the SELL submission path). The audit
    # row is built incrementally CROSS -> LATCH -> TP_CANCEL -> SUBMIT ->
    # FILLS -> FINALIZE; full order-book depth is stored in
    # live_strategy_exit_book_snapshots only when the exit was pathological
    # (fill VWAP below the deep-capture threshold, or zero-fill / reject).
    # ------------------------------------------------------------------ #
    _EXIT_AUDIT_FIELDS = {
        "min_price_floor_text", "exit_intent_id", "exit_purpose",
        "entry_intent_id", "deal_id", "condition_id", "token_id",
        "cross_detected_at", "cross_exchange_timestamp_ms",
        "cross_book_generation", "cross_book_hash", "cross_book_age_ms",
        "cross_receive_latency_ms", "cross_best_bid_text",
        "cross_best_bid_size_text", "cross_trigger_id", "cross_frame_source",
        "latched_at", "latch_best_bid_text", "latch_exchange_timestamp_ms",
        "latch_book_generation", "latch_book_hash", "latch_book_age_ms",
        "latch_source", "latch_liquidity_hash",
        "tp_cancel_intent_id", "tp_cancel_started_at", "tp_cancel_confirmed_at",
        "tp_cancel_result", "prior_exit_cancel_intent_id",
        "prior_exit_cancel_result",
        "submitted_at", "submit_best_bid_text", "submit_best_bid_size_text",
        "submit_book_generation", "submit_book_hash", "submit_book_age_ms",
        "submit_frame_hash", "requested_shares_text", "clob_status",
        "remote_order_id",
        "expected_vwap_at_submit_text", "expected_vwap_method",
        "expected_fillable_shares_text",
        "first_fill_at", "last_fill_at", "actual_fill_shares_text",
        "actual_fill_vwap_text", "actual_fill_fees_text",
        "detection_latency_ms", "execution_latency_ms", "frame_to_submit_ms",
        "stop_to_submit_latency_ms", "first_eval_latency_ms", "settlement_wait",
        "cross_count", "uncross_count", "min_bid_seen_text", "attempt_count",
        "loss_detection_text", "loss_execution_text", "loss_fill_text",
        "root_cause", "primary_cause", "exit_outcome", "technical_behavior",
        "classified_at", "classifier_version",
        "evidence_quality", "deep_capture",
        # Entry-liquidity parity (async exit-forensics drain task only).
        "submit_best_ask_text", "submit_depth_at_066_text",
        "submit_depth_at_060_text", "submit_depth_at_055_text",
        "submit_depth_at_046_text", "full_ladder_captured_synchronously",
    }

    _EXIT_BOOK_SNAPSHOT_FIELDS = {
        "exit_intent_id", "materialized_at", "book_source", "book_generation",
        "book_update_number", "book_message_hash", "exchange_timestamp_ms",
        "exchange_age_ms", "receive_latency_ms", "best_bid_text",
        "best_ask_text", "best_bid_size_text", "bids_json", "asks_json",
        "level_count", "truncated",
    }

    def record_exit_audit(
        self,
        exit_audit_id: str,
        *,
        position_id: str,
        event_id: str,
        episode_seq: int = 1,
        **fields: Any,
    ) -> None:
        payload = {
            key: fields[key] for key in fields if key in self._EXIT_AUDIT_FIELDS
        }
        ts = now_iso()
        columns = [
            "exit_audit_id", "position_id", "episode_seq", "event_id",
            "created_at", "updated_at", *payload.keys(),
        ]
        values = [
            exit_audit_id, position_id, int(episode_seq), event_id,
            ts, ts, *payload.values(),
        ]
        updates = ",".join(f"{key}=excluded.{key}" for key in payload)
        set_clause = (
            f"updated_at=excluded.updated_at,{updates}"
            if updates
            else "updated_at=excluded.updated_at"
        )
        placeholders = ",".join("?" for _ in columns)
        with self.base.connect() as conn:
            conn.execute(
                f"""
                INSERT INTO live_strategy_exit_audit({",".join(columns)})
                VALUES({placeholders})
                ON CONFLICT(exit_audit_id) DO UPDATE SET {set_clause}
                """,
                values,
            )
            conn.commit()

    def record_exit_book_snapshot(
        self,
        snapshot_id: str,
        *,
        exit_audit_id: str,
        position_id: str,
        phase: str,
        captured_at: str,
        **fields: Any,
    ) -> None:
        payload = {
            key: fields[key]
            for key in fields
            if key in self._EXIT_BOOK_SNAPSHOT_FIELDS
        }
        columns = [
            "snapshot_id", "exit_audit_id", "position_id", "phase",
            "captured_at", "created_at", *payload.keys(),
        ]
        values = [
            snapshot_id, exit_audit_id, position_id, phase,
            captured_at, now_iso(), *payload.values(),
        ]
        placeholders = ",".join("?" for _ in columns)
        with self.base.connect() as conn:
            conn.execute(
                f"""
                INSERT OR IGNORE INTO live_strategy_exit_book_snapshots(
                    {",".join(columns)}
                ) VALUES({placeholders})
                """,
                values,
            )
            conn.commit()

    def exit_audit(
        self, position_id: str, *, episode_seq: int = 1
    ) -> dict[str, Any] | None:
        if not position_id:
            return None
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_strategy_exit_audit "
                "WHERE position_id=? AND episode_seq=?",
                (position_id, int(episode_seq)),
            ).fetchone()
        return row_to_dict(row) if row is not None else None

    def exit_book_snapshots(self, exit_audit_id: str) -> list[dict[str, Any]]:
        if not exit_audit_id:
            return []
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_strategy_exit_book_snapshots "
                "WHERE exit_audit_id=? ORDER BY captured_at",
                (exit_audit_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    def entry_intent_id_for_event(self, event_id: str) -> str:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT entry_intent_id FROM live_event_states WHERE event_id=?",
                (event_id,),
            ).fetchone()
        return str(row["entry_intent_id"]) if row and row["entry_intent_id"] else ""

    def require_exit_reconciliation(
        self,
        position_id: str,
    ) -> None:
        """Fail closed until remote order/fill truth is known."""
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT event_id,remaining_shares_text
                FROM live_strategy_positions
                WHERE position_id=?
                """,
                (position_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(position_id)
            remaining = (
                decimal_value(row["remaining_shares_text"])
                or Decimal("0")
            )
            if remaining > 0:
                conn.execute(
                    """
                    UPDATE live_strategy_positions
                    SET state='EXIT_RECONCILIATION_REQUIRED',
                        stop_stage=MAX(stop_stage,1),
                        updated_at=?
                    WHERE position_id=?
                    """,
                    (ts, position_id),
                )
                conn.execute(
                    """
                    UPDATE live_event_states
                    SET status='EXIT_RECONCILIATION_REQUIRED',updated_at=?
                    WHERE event_id=?
                    """,
                    (ts, row["event_id"]),
                )
            conn.commit()

    def clear_exit_reconciliation(
        self,
        position_id: str,
    ) -> None:
        """Return a reconciled, still-open latched position to EXITING."""
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE live_strategy_positions
                SET state='EXITING',updated_at=?
                WHERE position_id=?
                  AND state='EXIT_RECONCILIATION_REQUIRED'
                  AND stop_stage>=1
                  AND CAST(remaining_shares_text AS REAL)>0
                """,
                (ts, position_id),
            )
            conn.execute(
                """
                UPDATE live_event_states
                SET status='EXITING',updated_at=?
                WHERE event_id=(
                    SELECT event_id FROM live_strategy_positions
                    WHERE position_id=? AND state='EXITING'
                )
                """,
                (ts, position_id),
            )
            conn.commit()

    def note_exit_liquidity_wait(
        self,
        position_id: str,
        book_hash: str,
    ) -> bool:
        """Persist one no-liquidity observation per distinct book state."""
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT last_exit_book_hash,stop_stage,remaining_shares_text
                FROM live_strategy_positions
                WHERE position_id=?
                """,
                (position_id,),
            ).fetchone()
            if (
                row is None
                or int(row["stop_stage"] or 0) < 1
                or (decimal_value(row["remaining_shares_text"]) or Decimal("0")) <= 0
                or str(row["last_exit_book_hash"] or "") == book_hash
            ):
                conn.rollback()
                return False
            conn.execute(
                """
                UPDATE live_strategy_positions
                SET last_exit_book_hash=?,updated_at=?
                WHERE position_id=?
                """,
                (book_hash, ts, position_id),
            )
            conn.commit()
        return True

    def reserve_position_intent(
        self,
        position: dict[str, Any],
        *,
        action: str,
        purpose: str,
        order_type: str,
        shares: Decimal,
        price_limit: Decimal,
        book_hash: str,
    ) -> dict[str, Any]:
        position_id = str(position["position_id"])
        base_identity = (
            f"{position_id}:{purpose}:{position.get('stop_stage', 0)}:{book_hash}"
        )
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                """
                SELECT * FROM live_strategy_intents
                WHERE position_id=? AND action=?
                  AND state NOT IN ('FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED','REJECTED','FAILED','SETTLED')
                ORDER BY created_at DESC LIMIT 1
                """,
                (position_id, action),
            ).fetchone()
            if active is not None:
                conn.rollback()
                return {**(row_to_dict(active) or {}), "_duplicate": True}

            prior_attempts = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM live_strategy_intents
                    WHERE position_id=? AND action=? AND purpose=?
                    """,
                    (position_id, action, purpose),
                ).fetchone()[0]
                or 0
            )

            identity = (
                base_identity
                if prior_attempts == 0
                else f"{base_identity}:retry:{prior_attempts}"
            )
            intent_id = stable_id("intent", identity)

            conn.execute(
                """
                INSERT INTO live_strategy_intents(
                    intent_id,correlation_id,event_id,condition_id,position_id,action,purpose,
                    token_id,side,state,order_type,requested_shares_text,price_limit_text,
                    last_book_hash,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,'RESERVED',?,?,?,?,?,?)
                """,
                (
                    intent_id, stable_id("correlation", identity), position["event_id"],
                    position["condition_id"], position_id, action, purpose,
                    position["token_id"], "SELL", order_type, canonical_decimal(shares),
                    canonical_decimal(price_limit), book_hash, ts, ts,
                ),
            )
            column = "tp_intent_id" if purpose == "TAKE_PROFIT" else "active_exit_intent_id"
            state = "TP_OPEN" if purpose == "TAKE_PROFIT" else "EXITING"
            conn.execute(
                f"UPDATE live_strategy_positions SET {column}=?,state=?,updated_at=? WHERE position_id=?",
                (intent_id, state, ts, position_id),
            )
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            conn.commit()
        self._inflight_submission_intents.add(intent_id)
        return row_to_dict(row) or {}

    def mark_waiting_sellable(
        self,
        intent_id: str,
        *,
        reason: str,
        normalized_error: str | None = None,
    ) -> dict[str, Any]:
        """Keep a local-only SELL intent pending until token balance is sellable.

        This state is valid only when there is no known live remote order.
        sellable_shares is reset to zero so the runtime will not repeatedly
        submit from stale local sellability.
        """
        ts = now_iso()

        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                """
                SELECT position_id,purpose,remote_order_id
                FROM live_strategy_intents
                WHERE intent_id=?
                """,
                (intent_id,),
            ).fetchone()

            if row is None:
                conn.rollback()
                raise KeyError(intent_id)

            if row["remote_order_id"]:
                conn.rollback()
                raise RuntimeError(
                    "WAITING_SELLABLE cannot be applied to a remote order"
                )

            conn.execute(
                """
                UPDATE live_strategy_intents
                SET state='WAITING_SELLABLE',
                    reason_code=?,
                    normalized_error=COALESCE(?,normalized_error),
                    updated_at=?
                WHERE intent_id=?
                """,
                (reason, normalized_error, ts, intent_id),
            )

            if row["position_id"]:
                position_state = (
                    "TP_OPEN"
                    if row["purpose"] == "TAKE_PROFIT"
                    else "EXITING"
                )
                conn.execute(
                    """
                    UPDATE live_strategy_positions
                    SET sellable_shares_text='0',
                        state=?,
                        updated_at=?
                    WHERE position_id=?
                    """,
                    (position_state, ts, row["position_id"]),
                )

            updated = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()

            conn.commit()

        return row_to_dict(updated) or {}

    def finalize_position_intent_failure(
        self,
        intent_id: str,
        *,
        state: str,
        reason: str | None,
        normalized_error: str | None = None,
    ) -> None:
        """Finalize a definitively non-live local position order attempt.

        This must never be used for UNKNOWN_AFTER_SUBMISSION because a remote
        order may exist in that case.
        """
        if state not in {"FAILED", "REJECTED", "ZERO_FILL"}:
            raise ValueError(
                f"invalid terminal position intent state: {state}"
            )

        ts = now_iso()

        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                """
                SELECT position_id,purpose,remote_order_id,last_book_hash
                FROM live_strategy_intents
                WHERE intent_id=?
                """,
                (intent_id,),
            ).fetchone()

            if row is None:
                conn.rollback()
                raise KeyError(intent_id)

            if row["remote_order_id"]:
                conn.rollback()
                raise RuntimeError(
                    "cannot terminalize local-only failure with remote_order_id"
                )

            conn.execute(
                """
                UPDATE live_strategy_intents
                SET state=?,
                    reason_code=?,
                    normalized_error=COALESCE(?,normalized_error),
                    final_at=?,
                    updated_at=?
                WHERE intent_id=?
                """,
                (
                    state,
                    reason,
                    normalized_error,
                    ts,
                    ts,
                    intent_id,
                ),
            )

            if row["position_id"]:
                column = (
                    "tp_intent_id"
                    if row["purpose"] == "TAKE_PROFIT"
                    else "active_exit_intent_id"
                )

                position = conn.execute(
                    f"""
                    SELECT {column},remaining_shares_text,stop_stage
                    FROM live_strategy_positions
                    WHERE position_id=?
                    """,
                    (row["position_id"],),
                ).fetchone()

                if (
                    position is not None
                    and str(position[column] or "") == intent_id
                ):
                    remaining = (
                        decimal_value(
                            position["remaining_shares_text"]
                        )
                        or Decimal("0")
                    )
                    latched_exit = (
                        row["purpose"] == "STOP_066"
                        and remaining > 0
                    )
                    next_state = (
                        "EXITING"
                        if latched_exit
                        else "OPEN"
                    )
                    next_stage = max(
                        int(position["stop_stage"] or 0),
                        1 if latched_exit else 0,
                    )

                    conn.execute(
                        f"""
                        UPDATE live_strategy_positions
                        SET {column}=NULL,
                            state=CASE WHEN ? > 0 THEN ? ELSE state END,
                            stop_stage=?,
                            last_exit_book_hash=CASE
                                WHEN ? THEN ? ELSE last_exit_book_hash
                            END,
                            updated_at=?
                        WHERE position_id=?
                        """,
                        (
                            1 if remaining > 0 else 0,
                            next_state,
                            next_stage,
                            1 if latched_exit else 0,
                            row["last_book_hash"],
                            ts,
                            row["position_id"],
                        ),
                    )

            conn.commit()

    def resolve_unknown_closed_fak_zero_fill(
        self,
        intent_id: str,
        *,
        authoritative_balance: Decimal,
        identity_verified: bool,
        matching_open_orders: int,
        matching_sell_trades: int,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Resolve a proven zero-fill FAK whose POST response was lost.

        This accepts only an UNKNOWN-after-submission STOP on a resolved
        winning market when authenticated remote evidence proves that every
        acquired token remains and no SELL trade or open order exists.
        """
        if not identity_verified:
            raise RuntimeError("remote identity is not verified")
        if matching_open_orders != 0:
            raise RuntimeError("matching remote order still exists")
        if matching_sell_trades != 0:
            raise RuntimeError("matching remote SELL trade exists")

        ts = now_iso()
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT
                    i.*,
                    p.state AS position_state,
                    p.acquired_shares_text,
                    p.remaining_shares_text AS position_remaining_shares_text,
                    p.exit_value_text,
                    p.cost_all_in_text,
                    p.realized_pnl_text AS position_realized_pnl_text,
                    p.resolved_winner,
                    p.active_exit_intent_id,
                    p.tp_intent_id
                FROM live_strategy_intents AS i
                JOIN live_strategy_positions AS p
                  ON p.position_id=i.position_id
                WHERE i.intent_id=?
                """,
                (intent_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(intent_id)

            market = conn.execute(
                "SELECT market_resolved,accepting_orders,winning_asset_id,"
                "yes_token_id,no_token_id,source "
                "FROM live_markets WHERE condition_id=?",
                (str(row["condition_id"]),),
            ).fetchone()
            attempt = conn.execute(
                """
                SELECT result_status,success,error_code
                FROM live_order_attempts
                WHERE intent_id=? AND operation='CREATE_ORDER' AND phase='RESULT'
                ORDER BY occurred_at DESC LIMIT 1
                """,
                (intent_id,),
            ).fetchone()
            fill_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM live_strategy_fills WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()[0]
                or 0
            )

            failures: list[str] = []
            if str(row["state"] or "").upper() != "RECONCILIATION_REQUIRED":
                failures.append("intent is not RECONCILIATION_REQUIRED")
            if row["remote_order_id"]:
                failures.append("intent already has remote_order_id")
            if str(row["action"] or "").upper() != "EXIT":
                failures.append("intent is not EXIT")
            if str(row["purpose"] or "").upper() != "STOP_066":
                failures.append("intent is not STOP_066")
            if str(row["order_type"] or "").upper() != "FAK":
                failures.append("intent is not FAK")
            if not row["submitted_at"]:
                failures.append("intent was never submitted")
            if (decimal_value(row["filled_shares_text"]) or Decimal("0")) != 0:
                failures.append("intent has local filled shares")
            if fill_count != 0:
                failures.append("intent has durable fills")
            if attempt is None or str(attempt["result_status"] or "").upper() != "UNKNOWN":
                failures.append("latest CREATE_ORDER attempt is not UNKNOWN")
            if attempt is not None and attempt["success"] not in {None, 0}:
                failures.append("UNKNOWN attempt is marked successful")
            if market is None or not (
                bool(market["market_resolved"])
                or not bool(market["accepting_orders"])
            ):
                failures.append("market is still open")
            if market is not None and str(market["source"] or "").upper() not in {
                "PUBLIC_REST",
                "POLYMARKET_PUBLIC_REST",
            }:
                failures.append("market result is not from public REST")
            if market is not None and str(row["token_id"] or "") not in {
                str(market["yes_token_id"] or ""),
                str(market["no_token_id"] or ""),
            }:
                failures.append("position token is outside the resolved market")
            if str(row["position_state"] or "").upper() != "REDEEM_PENDING":
                failures.append("position is not REDEEM_PENDING")
            if int(row["resolved_winner"] or 0) != 1:
                failures.append("position is not a resolved winner")
            if str(row["active_exit_intent_id"] or "") != intent_id:
                failures.append("intent is not the active exit link")

            acquired = decimal_value(row["acquired_shares_text"]) or Decimal("0")
            if authoritative_balance != acquired:
                failures.append(
                    "authoritative balance does not equal acquired shares"
                )
            if failures:
                conn.rollback()
                raise RuntimeError("; ".join(failures))

            official_winner = (
                str(market["winning_asset_id"] or "")
                == str(row["token_id"] or "")
            )
            target_position_state = (
                "REDEEM_PENDING" if official_winner else "RESOLVED_LOSER"
            )
            if official_winner:
                corrected_pnl = (
                    decimal_value(row["position_realized_pnl_text"])
                    or Decimal("0")
                )
            else:
                corrected_pnl = (
                    decimal_value(row["exit_value_text"])
                    or Decimal("0")
                ) - (
                    decimal_value(row["cost_all_in_text"])
                    or Decimal("0")
                )

            before = {
                "intent_state": str(row["state"]),
                "position_state": str(row["position_state"]),
                "active_exit_intent_id": str(row["active_exit_intent_id"]),
                "authoritative_balance": canonical_decimal(
                    authoritative_balance
                ),
                "acquired_shares": canonical_decimal(acquired),
                "official_winner": official_winner,
            }
            conn.execute(
                """
                UPDATE live_strategy_intents
                SET state='ZERO_FILL',
                    reason_code='OPERATOR_VERIFIED_UNKNOWN_FAK_ZERO_FILL',
                    final_at=?,updated_at=?
                WHERE intent_id=? AND state='RECONCILIATION_REQUIRED'
                """,
                (ts, ts, intent_id),
            )
            conn.execute(
                """
                UPDATE live_strategy_positions
                SET active_exit_intent_id=NULL,
                    state=?,
                    resolved_winner=?,
                    realized_pnl_text=?,
                    updated_at=?
                WHERE position_id=?
                  AND active_exit_intent_id=?
                  AND state='REDEEM_PENDING'
                  AND resolved_winner=1
                """,
                (
                    target_position_state,
                    1 if official_winner else 0,
                    canonical_decimal(corrected_pnl),
                    ts,
                    str(row["position_id"]),
                    intent_id,
                ),
            )
            if not official_winner:
                conn.execute(
                    "UPDATE live_event_states SET status='RESOLVED_LOSER',"
                    "resolved_at=COALESCE(resolved_at,?),updated_at=? "
                    "WHERE event_id=?",
                    (ts, ts, str(row["event_id"])),
                )
                conn.execute(
                    """
                    UPDATE live_strategy_deals
                    SET state='RESOLVED_LOSER',
                        realized_pnl_text=?,
                        final_reason='MARKET_RESOLUTION',
                        closed_at=COALESCE(closed_at,?),
                        updated_at=?
                    WHERE event_id=?
                    """,
                    (
                        canonical_decimal(corrected_pnl),
                        ts,
                        ts,
                        str(row["event_id"]),
                    ),
                )
                day_key = datetime.now(
                    ZoneInfo("Asia/Jerusalem")
                ).date().isoformat()
                conn.execute(
                    """
                    INSERT INTO live_daily_limits(
                        day_key,timezone,created_at,updated_at
                    ) VALUES(?,'Asia/Jerusalem',?,?)
                    ON CONFLICT(day_key) DO NOTHING
                    """,
                    (day_key, ts, ts),
                )
                conn.execute(
                    """
                    UPDATE live_daily_limits
                    SET realized_pnl_usd=realized_pnl_usd+?,
                        consecutive_losing_deals=consecutive_losing_deals+1,
                        updated_at=?
                    WHERE day_key=?
                    """,
                    (canonical_decimal(corrected_pnl), ts, day_key),
                )
            updated = conn.execute(
                """
                SELECT i.state AS intent_state,p.state AS position_state,
                       p.active_exit_intent_id
                FROM live_strategy_intents AS i
                JOIN live_strategy_positions AS p ON p.position_id=i.position_id
                WHERE i.intent_id=?
                """,
                (intent_id,),
            ).fetchone()
            if (
                updated is None
                or str(updated["intent_state"]) != "ZERO_FILL"
                or str(updated["position_state"]) != target_position_state
                or updated["active_exit_intent_id"] is not None
            ):
                conn.rollback()
                raise RuntimeError("recovery postcondition failed")
            after = row_to_dict(updated) or {}
            conn.commit()

        evidence = {
            "intent_id": intent_id,
            "identity_verified": identity_verified,
            "matching_open_orders": matching_open_orders,
            "matching_sell_trades": matching_sell_trades,
            "before": before,
            "after": after,
        }
        self.base.audit(
            actor,
            "resolve_unknown_closed_fak_zero_fill",
            "ok",
            "OPERATOR_VERIFIED_UNKNOWN_FAK_ZERO_FILL",
            evidence,
        )
        self.timeline(
            severity="WARNING",
            category="RECONCILIATION",
            component="operator_recovery",
            source=actor,
            event_id=str(row["event_id"]),
            condition_id=str(row["condition_id"]),
            token_id=str(row["token_id"]),
            side="SELL",
            position_id=str(row["position_id"]),
            intent_id=intent_id,
            requested_action="RESOLVE_UNKNOWN_FAK_ZERO_FILL",
            reason_code="OPERATOR_VERIFIED_UNKNOWN_FAK_ZERO_FILL",
            previous_state="RECONCILIATION_REQUIRED",
            new_state="ZERO_FILL",
            result_status="VERIFIED",
            requested_shares_text=str(row["requested_shares_text"] or "0"),
            filled_shares_text="0",
            remaining_shares_text=str(
                row["position_remaining_shares_text"] or "0"
            ),
            parameters_json=evidence,
        )
        return evidence

    def resolve_rejected_entry_without_remote_id(
        self,
        intent_id: str,
        *,
        authoritative_balance: Decimal,
        identity_verified: bool,
        matching_open_orders: int,
        matching_trades: int,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Close an ENTRY the CLOB refused (HTTP rejection, no order id).

        The adapter records any SDK exception as UNKNOWN, so a plain
        rejection (e.g. an invalid signature) leaves the intent in
        RECONCILIATION_REQUIRED forever and entries stay paused. This accepts
        only that exact shape, and only when authenticated remote evidence
        shows nothing happened on the token: zero balance, no open order and
        no trade. The intent then closes as a zero fill, the same way the
        runtime closes any entry that bought nothing.
        """
        if not identity_verified:
            raise RuntimeError("remote identity is not verified")
        if matching_open_orders != 0:
            raise RuntimeError("matching remote order still exists")
        if matching_trades != 0:
            raise RuntimeError("matching remote trade exists")
        if authoritative_balance != 0:
            raise RuntimeError("authoritative token balance is not zero")

        reason = "OPERATOR_VERIFIED_REJECTED_ENTRY"
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(intent_id)
            attempt = conn.execute(
                """
                SELECT result_status,success,exception_type,remote_order_id
                FROM live_order_attempts
                WHERE intent_id=? AND operation='CREATE_ORDER' AND phase='RESULT'
                ORDER BY occurred_at DESC LIMIT 1
                """,
                (intent_id,),
            ).fetchone()
            fill_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM live_strategy_fills WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()[0]
                or 0
            )
            failures: list[str] = []
            if str(row["state"] or "").upper() != "RECONCILIATION_REQUIRED":
                failures.append("intent is not RECONCILIATION_REQUIRED")
            if str(row["action"] or "").upper() != "ENTRY":
                failures.append("intent is not ENTRY")
            if str(row["purpose"] or "").upper() != "ENTRY":
                failures.append("intent purpose is not ENTRY")
            if row["remote_order_id"]:
                failures.append("intent already has remote_order_id")
            if row["position_id"]:
                failures.append("intent is linked to a position")
            if (decimal_value(row["filled_shares_text"]) or Decimal("0")) != 0:
                failures.append("intent has local filled shares")
            if fill_count != 0:
                failures.append("intent has durable fills")
            if attempt is None:
                failures.append("no CREATE_ORDER result recorded")
            else:
                if str(attempt["exception_type"] or "") != "RequestRejectedError":
                    failures.append("latest CREATE_ORDER was not an HTTP rejection")
                if attempt["success"] not in {None, 0}:
                    failures.append("latest CREATE_ORDER is marked successful")
                if attempt["remote_order_id"]:
                    failures.append("latest CREATE_ORDER returned an order id")
            if failures:
                conn.rollback()
                raise RuntimeError("; ".join(failures))
            before = {
                "intent_state": str(row["state"]),
                "reason_code": str(row["reason_code"] or ""),
                "exception_type": str(attempt["exception_type"]),
            }
            conn.execute(
                """
                UPDATE live_strategy_intents
                SET state='ZERO_FILL',reason_code=?,final_at=?,updated_at=?
                WHERE intent_id=? AND state='RECONCILIATION_REQUIRED'
                """,
                (reason, ts, ts, intent_id),
            )
            conn.execute(
                "UPDATE live_event_states SET status='ENTRY_ZERO_FILL',updated_at=? "
                "WHERE event_id=? AND entry_intent_id=?",
                (ts, str(row["event_id"]), intent_id),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals SET state='CLOSED',final_reason=?,
                    closed_at=COALESCE(closed_at,?),updated_at=?
                WHERE entry_intent_id=? AND COALESCE(position_id,'')=''
                """,
                (reason, ts, ts, intent_id),
            )
            updated = conn.execute(
                "SELECT state FROM live_strategy_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if updated is None or str(updated["state"]) != "ZERO_FILL":
                conn.rollback()
                raise RuntimeError("recovery postcondition failed")
            conn.commit()

        evidence = {
            "intent_id": intent_id,
            "identity_verified": identity_verified,
            "authoritative_balance": canonical_decimal(authoritative_balance),
            "matching_open_orders": matching_open_orders,
            "matching_trades": matching_trades,
            "before": before,
            "after": {"intent_state": "ZERO_FILL"},
        }
        self.base.audit(
            actor, "resolve_rejected_entry", "ok", reason, evidence,
        )
        self.timeline(
            severity="WARNING",
            category="RECONCILIATION",
            component="operator_recovery",
            source=actor,
            event_id=str(row["event_id"]),
            condition_id=str(row["condition_id"]),
            token_id=str(row["token_id"]),
            side="BUY",
            intent_id=intent_id,
            requested_action="RESOLVE_REJECTED_ENTRY",
            reason_code=reason,
            previous_state="RECONCILIATION_REQUIRED",
            new_state="ZERO_FILL",
            result_status="VERIFIED",
            requested_shares_text=str(row["requested_shares_text"] or "0"),
            filled_shares_text="0",
            remaining_shares_text="0",
            parameters_json=evidence,
        )
        return evidence

    def cancel_tp(self, position_id: str, reason: str) -> dict[str, Any] | None:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            position = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            if position is None or not position["tp_intent_id"]:
                conn.rollback()
                return None
            intent_id = position["tp_intent_id"]
            conn.execute(
                """
                UPDATE live_strategy_intents SET state='CANCEL_REQUESTED',reason_code=?,
                    updated_at=? WHERE intent_id=?
                """,
                (reason, ts, intent_id),
            )
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(row)

    def cancel_active_exit(self, position_id: str, reason: str) -> dict[str, Any] | None:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            position = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            if position is None or not position["active_exit_intent_id"]:
                conn.rollback()
                return None
            intent_id = position["active_exit_intent_id"]
            conn.execute(
                """
                UPDATE live_strategy_intents SET state='CANCEL_REQUESTED',reason_code=?,
                    updated_at=? WHERE intent_id=?
                """,
                (reason, ts, intent_id),
            )
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(row)

    FINAL_EXIT_INTENT_STATES = frozenset({"FILLED", "PARTIAL_FINAL"})

    def finalize_exit_intent_state(
        self, intent_id: str, *, final_state: str, reason: str
    ) -> bool:
        """Close out an EXIT/TP intent whose remote order can no longer fill.

        Exit intents used to reach a final state only as a side effect of
        applying a *new* fill. When the last fill was already recorded the
        delta is zero, so an order that finished with an unsellable remainder
        (below min_order_size) stayed non-final forever and held entries down
        as an UNRESOLVED_INTENT.

        This only rewrites the intent's own lifecycle columns. Position
        accounting is untouched -- by this point the fills are already applied
        and the position has settled itself (typically to DUST).
        """
        if final_state not in self.FINAL_EXIT_INTENT_STATES:
            return False
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT action,state,position_id,purpose FROM live_strategy_intents "
                "WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if (
                row is None
                or str(row["action"]) not in {"EXIT", "TP"}
                or str(row["state"]) in FINAL_INTENT_STATES
            ):
                conn.rollback()
                return False
            conn.execute(
                "UPDATE live_strategy_intents "
                "SET state=?,reason_code=?,final_at=?,updated_at=? WHERE intent_id=?",
                (final_state, reason, ts, ts, intent_id),
            )
            if row["position_id"]:
                column = (
                    "tp_intent_id"
                    if row["purpose"] == "TAKE_PROFIT"
                    else "active_exit_intent_id"
                )
                conn.execute(
                    f"UPDATE live_strategy_positions SET {column}=NULL,updated_at=? "
                    f"WHERE position_id=? AND {column}=?",
                    (ts, row["position_id"], intent_id),
                )
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    ts, "reconciliation", "exit_intent_finalized", "ok", reason,
                    json.dumps({
                        "intent_id": intent_id,
                        "from_state": str(row["state"]),
                        "to_state": final_state,
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return True

    def finalize_cancel(self, intent_id: str, success: bool, reason: str) -> None:
        state = "CANCELED" if success else "CANCEL_UNCERTAIN"
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT position_id,purpose FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            conn.execute(
                """
                UPDATE live_strategy_intents SET state=?,reason_code=?,final_at=?,updated_at=?
                WHERE intent_id=?
                """,
                (state, reason, ts if success else None, ts, intent_id),
            )
            if row and row["position_id"]:
                column = (
                    "tp_intent_id" if row["purpose"] == "TAKE_PROFIT" else "active_exit_intent_id"
                )
                conn.execute(
                    f"""
                    UPDATE live_strategy_positions SET {column}=NULL,
                        state=CASE
                            WHEN state NOT IN (
                                'OPEN', 'TP_OPEN', 'EXITING',
                                'EXIT_RECONCILIATION_REQUIRED'
                            ) THEN state
                            WHEN ? THEN 'OPEN'
                            ELSE 'EXIT_RECONCILIATION_REQUIRED'
                        END,
                        updated_at=? WHERE position_id=?
                    """,
                    (1 if success else 0, ts, row["position_id"]),
                )
            conn.commit()

    def apply_exit_fill(
        self,
        *,
        position_id: str,
        intent_id: str,
        sold_shares: Decimal,
        average_price: Decimal,
        fees: Decimal,
        final_state: str,
        min_sellable: Decimal,
        purpose: str,
        book_hash: str,
        cumulative_filled_shares: Decimal | None = None,
        cumulative_notional: Decimal | None = None,
        cumulative_fees: Decimal | None = None,
    ) -> dict[str, Any]:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(position_id)
            intent_row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?", (intent_id,)
            ).fetchone()
            if intent_row is None:
                conn.rollback()
                raise KeyError(intent_id)
            remaining_before = decimal_value(row["remaining_shares_text"]) or Decimal("0")
            prior_intent_filled = (
                decimal_value(intent_row["filled_shares_text"]) or Decimal("0")
            )
            prior_intent_average = (
                decimal_value(intent_row["average_price_text"]) or Decimal("0")
            )
            prior_intent_fees = (
                decimal_value(intent_row["fee_text"]) or Decimal("0")
            )
            prior_intent_notional = prior_intent_filled * prior_intent_average
            if cumulative_filled_shares is not None:
                target_filled = max(prior_intent_filled, cumulative_filled_shares)
                target_notional = max(
                    prior_intent_notional,
                    cumulative_notional
                    if cumulative_notional is not None
                    else target_filled * average_price,
                )
                target_fees = max(
                    prior_intent_fees,
                    cumulative_fees
                    if cumulative_fees is not None
                    else prior_intent_fees + fees,
                )
                delta_shares = target_filled - prior_intent_filled
                delta_notional = target_notional - prior_intent_notional
                delta_fees = target_fees - prior_intent_fees
            else:
                delta_shares = max(Decimal("0"), sold_shares)
                delta_notional = delta_shares * average_price
                delta_fees = max(Decimal("0"), fees)
                target_filled = prior_intent_filled + delta_shares
                target_notional = prior_intent_notional + delta_notional
                target_fees = prior_intent_fees + delta_fees
            exit_value_before = decimal_value(row["exit_value_text"]) or Decimal("0")
            exit_fees_before = decimal_value(row["exit_fees_text"]) or Decimal("0")
            acquired = decimal_value(row["acquired_shares_text"]) or Decimal("0")
            if (
                cumulative_filled_shares is not None
                and prior_intent_filled == 0
                and exit_value_before == 0
                and remaining_before < acquired
            ):
                # A lagging positions response may have reduced local shares
                # before maker fills were attributed. With no accounted exit
                # proceeds and no other filled exit intent, rebuild the
                # pre-exit baseline atomically before applying execution truth.
                other_rows = conn.execute(
                    "SELECT filled_shares_text FROM live_strategy_intents "
                    "WHERE position_id=? AND intent_id<>? "
                    "AND action IN ('EXIT','TP')",
                    (position_id, intent_id),
                ).fetchall()
                other_exit_filled = sum(
                    (
                        decimal_value(item["filled_shares_text"])
                        or Decimal("0")
                        for item in other_rows
                    ),
                    Decimal("0"),
                )
                if other_exit_filled == 0:
                    remaining_before = acquired
            actual_sold = min(delta_shares, remaining_before)
            remaining = remaining_before - actual_sold
            applied_notional = (
                delta_notional * actual_sold / delta_shares
                if delta_shares > 0 else Decimal("0")
            )
            applied_fees = (
                delta_fees * actual_sold / delta_shares
                if delta_shares > 0 else Decimal("0")
            )
            exit_value = exit_value_before + applied_notional
            exit_fees = exit_fees_before + applied_fees
            cost = decimal_value(row["cost_all_in_text"]) or Decimal("0")
            allocated_cost = cost * (acquired - remaining) / acquired if acquired > 0 else Decimal("0")
            pnl = exit_value - exit_fees - allocated_cost
            dust = remaining if Decimal("0") < remaining < min_sellable else Decimal("0")
            keep_active = bool(
                remaining > 0 and final_state == "PARTIAL"
                and intent_row and intent_row["order_type"] == "GTC"
            )
            if remaining == 0:
                position_state = "CLOSED"
            elif dust > 0:
                position_state = "DUST"
            elif final_state in {"UNKNOWN", "CANCEL_UNCERTAIN"}:
                position_state = "EXIT_RECONCILIATION_REQUIRED"
            elif purpose == "TAKE_PROFIT":
                position_state = "TP_OPEN"
            elif purpose == "STOP_066":
                position_state = "EXITING"
            elif keep_active:
                position_state = "EXITING"
            else:
                position_state = "OPEN"
            stop_stage = int(row["stop_stage"] or 0)
            if purpose == "STOP_066":
                stop_stage = max(stop_stage, 1)
            elif purpose in {"EMERGENCY_060", "EMERGENCY_OPERATOR"}:
                stop_stage = max(stop_stage, 2)
            conn.execute(
                """
                UPDATE live_strategy_positions SET
                    remaining_shares_text=?,sellable_shares_text=?,dust_shares_text=?,
                    exit_value_text=?,exit_fees_text=?,realized_pnl_text=?,state=?,
                    stop_stage=?,active_exit_intent_id=CASE
                        WHEN ? IN ('CLOSED','DUST') THEN NULL
                        WHEN ? THEN active_exit_intent_id ELSE NULL END,
                    tp_intent_id=CASE
                        WHEN ? IN ('CLOSED','DUST') THEN NULL
                        WHEN ?='TAKE_PROFIT' AND ?=1 THEN tp_intent_id
                        WHEN ?='TAKE_PROFIT' THEN NULL ELSE tp_intent_id END,
                    last_exit_book_hash=?,
                    updated_at=?,closed_at=CASE
                        WHEN ? IN ('CLOSED','DUST') THEN ? ELSE closed_at END
                WHERE position_id=?
                """,
                (
                    canonical_decimal(remaining), canonical_decimal(max(Decimal("0"), remaining-dust)),
                    canonical_decimal(dust), canonical_decimal(exit_value),
                    canonical_decimal(exit_fees), canonical_decimal(pnl), position_state,
                    stop_stage, position_state, 1 if keep_active else 0,
                    position_state, purpose, 1 if remaining > 0 else 0, purpose, book_hash,
                    ts, position_state, ts, position_id,
                ),
            )
            conn.execute(
                """
                UPDATE live_strategy_intents SET state=?,filled_shares_text=?,
                    average_price_text=?,fee_text=?,remaining_shares_text=?,
                    final_at=?,updated_at=? WHERE intent_id=?
                """,
                (
                    final_state, canonical_decimal(target_filled),
                    canonical_decimal(
                        target_notional / target_filled
                        if target_filled > 0 else Decimal("0")
                    ),
                    canonical_decimal(target_fees), canonical_decimal(remaining),
                    ts if final_state in FINAL_INTENT_STATES else None, ts, intent_id,
                ),
            )
            if position_state in {"CLOSED", "DUST"}:
                deal_state = "CLOSED" if position_state == "CLOSED" else "DUST"
                conn.execute(
                    """
                    UPDATE live_strategy_deals SET state=?,total_fees_text=?,
                        realized_pnl_text=?,final_reason=?,
                        closed_at=CASE WHEN ? IN ('CLOSED','DUST') THEN ?
                            ELSE closed_at END,updated_at=?
                    WHERE event_id=?
                    """,
                    (
                        deal_state,
                        canonical_decimal(
                            (decimal_value(row["entry_fees_text"]) or Decimal("0")) + exit_fees
                        ),
                        canonical_decimal(pnl), purpose,
                        position_state, ts, ts, row["event_id"],
                    ),
                )
                conn.execute(
                    "UPDATE live_event_states SET status=?,updated_at=? WHERE event_id=?",
                    (position_state, ts, row["event_id"]),
                )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(updated) or {}

    def mark_position_resolved(
        self,
        position_id: str,
        *,
        winner: bool,
        redeem_pending: bool,
        authoritative: bool = False,
    ) -> dict[str, Any]:
        ts = now_iso()
        state = "REDEEM_PENDING" if winner and redeem_pending else ("RESOLVED_WINNER" if winner else "RESOLVED_LOSER")
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(position_id)
            # Resolution must never bury an exit that may already exist
            # remotely: that is how a lost SELL turned into a silently
            # "settled" position. Only submission evidence blocks, though. An
            # intent that is still purely local (a TAKE_PROFIT parked in
            # WAITING_SELLABLE, say) has no remote effect to protect, so it
            # must not wedge the position out of resolution forever; the
            # caller cancels it once the market has resolved.
            final_states = tuple(sorted(FINAL_INTENT_STATES))
            blocking = conn.execute(
                "SELECT intent_id,state FROM live_strategy_intents "
                "WHERE intent_id IN (?,?) "
                "AND UPPER(state) NOT IN ("
                + ",".join("?" for _ in final_states)
                + ") AND (submitted_at IS NOT NULL "
                "OR remote_order_id IS NOT NULL "
                "OR UPPER(state)='RECONCILIATION_REQUIRED') LIMIT 1",
                (
                    str(row["active_exit_intent_id"] or ""),
                    str(row["tp_intent_id"] or ""),
                    *final_states,
                ),
            ).fetchone()
            if blocking is not None:
                conn.rollback()
                return row_to_dict(row) or {}
            current_state = str(row["state"]).upper()
            if (
                current_state in {"EXIT_RECONCILIATION_REQUIRED", "QUARANTINED"}
                and not authoritative
            ):
                conn.rollback()
                return row_to_dict(row) or {}
            correcting_authoritative_terminal_loser = bool(
                authoritative
                and not winner
                and current_state in {"RESOLVED_WINNER", "REDEEM_PENDING"}
            )
            if current_state == "REDEEMED":
                conn.rollback()
                return row_to_dict(row) or {}
            if (
                current_state in {"RESOLVED_LOSER", "RESOLVED_WINNER", "REDEEM_PENDING"}
                and not correcting_authoritative_terminal_loser
            ):
                conn.rollback()
                return row_to_dict(row) or {}
            remaining = decimal_value(row["remaining_shares_text"]) or Decimal("0")
            value = remaining if winner else Decimal("0")
            cost = decimal_value(row["cost_all_in_text"]) or Decimal("0")
            pnl = (decimal_value(row["exit_value_text"]) or Decimal("0")) + value - cost
            conn.execute(
                """
                UPDATE live_strategy_positions SET state=?,resolved_winner=?,
                    realized_pnl_text=?,updated_at=? WHERE position_id=?
                """,
                (state, 1 if winner else 0, canonical_decimal(pnl), ts, position_id),
            )
            conn.execute(
                "UPDATE live_event_states SET status=?,resolved_at=?,updated_at=? WHERE event_id=?",
                (state, ts, ts, row["event_id"]),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals SET state=?,realized_pnl_text=?,
                    final_reason='MARKET_RESOLUTION',
                    closed_at=CASE WHEN ?='RESOLVED_LOSER' THEN ? ELSE closed_at END,
                    updated_at=? WHERE event_id=?
                """,
                (state, canonical_decimal(pnl), state, ts, ts, row["event_id"]),
            )
            if not winner and not correcting_authoritative_terminal_loser:
                day_key = datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
                conn.execute(
                    """
                    INSERT INTO live_daily_limits(day_key,timezone,created_at,updated_at)
                    VALUES(?,'Asia/Jerusalem',?,?)
                    ON CONFLICT(day_key) DO NOTHING
                    """,
                    (day_key, ts, ts),
                )
                conn.execute(
                    """
                    UPDATE live_daily_limits SET
                        realized_pnl_usd=realized_pnl_usd+?,
                        consecutive_losing_deals=consecutive_losing_deals+1,
                        updated_at=? WHERE day_key=?
                    """,
                    (canonical_decimal(pnl), ts, day_key),
                )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(updated) or {}

    def unresolved_positions(self, condition_id: str | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT * FROM live_strategy_positions
            WHERE state NOT IN ('CLOSED','RESOLVED_LOSER','REDEEMED')
        """
        params: tuple[Any, ...] = ()
        if condition_id is not None:
            query += " AND condition_id=?"
            params = (condition_id,)
        query += " ORDER BY created_at"
        with self.base.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def mark_position_redeemed(self, position_id: str, transaction_hash: str) -> dict[str, Any]:
        ts = now_iso()
        transaction_hash = str(transaction_hash or "").strip()
        if not transaction_hash:
            raise ValueError("redemption transaction hash is required")
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError(position_id)
            if (
                str(row["state"] or "").upper()
                not in {"REDEEM_PENDING", "RESOLVED_WINNER"}
                or int(row["resolved_winner"] or 0) != 1
            ):
                conn.rollback()
                raise ValueError("position is not a verified resolved winner")
            conn.execute(
                """
                UPDATE live_strategy_positions SET state='REDEEMED',
                    remaining_shares_text='0',sellable_shares_text='0',dust_shares_text='0',
                    updated_at=?,closed_at=? WHERE position_id=?
                """,
                (ts, ts, position_id),
            )
            conn.execute(
                """
                UPDATE live_strategy_deals SET state='CLOSED',final_reason='REDEEMED',
                    realized_pnl_text=(SELECT realized_pnl_text FROM live_strategy_positions WHERE position_id=?),
                    closed_at=?,updated_at=? WHERE event_id=?
                """,
                (position_id, ts, ts, row["event_id"]),
            )
            conn.execute(
                "UPDATE live_event_states SET status='CLOSED',updated_at=? WHERE event_id=?",
                (ts, row["event_id"]),
            )
            redemption_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='live_redemptions'"
            ).fetchone()
            if redemption_table is not None:
                conn.execute(
                    "UPDATE live_redemptions SET transaction_hash=?,completed_at=?,"
                    "verification_status='VERIFIED' WHERE position_id=?",
                    (transaction_hash, ts, position_id),
                )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            conn.commit()
        return row_to_dict(updated) or {}

    def intent_by_remote_order(self, remote_order_id: str) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE remote_order_id=?",
                (remote_order_id,),
            ).fetchone()
        return row_to_dict(row)

    def apply_authoritative_exit_repair(
        self,
        *,
        position_id: str,
        intent_id: str,
        matched_shares: Decimal,
        matched_notional: Decimal,
        authoritative_balance: Decimal,
        verified_fill_shares: Decimal,
        verified_fill_notional: Decimal,
        verified_fill_fees: Decimal,
        min_sellable: Decimal,
        actor: str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]:
        """Rebuild one exit from linked execution and token-balance truth."""
        if matched_shares <= 0 or matched_notional <= 0:
            raise ValueError("authoritative exit amounts must be positive")
        if (
            verified_fill_shares != matched_shares
            or verified_fill_notional != matched_notional
        ):
            raise ValueError("durable fill evidence does not match order attempt")
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            position = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (str(position_id),),
            ).fetchone()
            intent = conn.execute(
                "SELECT * FROM live_strategy_intents WHERE intent_id=?",
                (str(intent_id),),
            ).fetchone()
            if position is None or intent is None:
                conn.rollback()
                raise KeyError(position_id if position is None else intent_id)
            if (
                str(intent["position_id"] or "") != str(position_id)
                or str(intent["action"] or "").upper() not in {"EXIT", "TP"}
            ):
                conn.rollback()
                raise ValueError("intent is not linked to the repaired position")
            acquired = (
                decimal_value(position["acquired_shares_text"])
                or Decimal("0")
            )
            if (
                authoritative_balance < 0
                or acquired - matched_shares != authoritative_balance
            ):
                conn.rollback()
                raise ValueError("authoritative balance arithmetic mismatch")
            other_rows = conn.execute(
                "SELECT i.intent_id,f.shares_text FROM live_strategy_intents AS i "
                "JOIN live_strategy_fills AS f ON f.intent_id=i.intent_id "
                "WHERE i.position_id=? AND i.intent_id<>? "
                "AND i.action IN ('EXIT','TP')",
                (str(position_id), str(intent_id)),
            ).fetchall()
            other_filled = sum(
                (
                    decimal_value(row["shares_text"]) or Decimal("0")
                    for row in other_rows
                ),
                Decimal("0"),
            )
            if other_filled != 0:
                conn.rollback()
                raise ValueError("other exit fills prevent isolated rebuild")

            before = row_to_dict(position) or {}
            purpose = str(intent["purpose"] or "RECONCILED_EXIT")
            remaining = authoritative_balance
            dust = (
                remaining
                if remaining > 0 and remaining < min_sellable
                else Decimal("0")
            )
            if remaining == 0:
                position_state = "CLOSED"
            elif dust > 0:
                position_state = "DUST"
            else:
                position_state = "OPEN"
            average_price = matched_notional / matched_shares
            exit_value = matched_notional
            exit_fees = verified_fill_fees
            cost = (
                decimal_value(position["cost_all_in_text"])
                or Decimal("0")
            )
            allocated_cost = (
                cost * matched_shares / acquired
                if acquired > 0 else Decimal("0")
            )
            pnl = exit_value - exit_fees - allocated_cost
            final_intent_state = (
                "FILLED" if remaining == 0 else "PARTIAL_FINAL"
            )
            conn.execute(
                """
                UPDATE live_strategy_positions SET
                    remaining_shares_text=?,sellable_shares_text=?,
                    dust_shares_text=?,exit_value_text=?,exit_fees_text=?,
                    realized_pnl_text=?,state=?,active_exit_intent_id=NULL,
                    tp_intent_id=NULL,last_exit_book_hash=?,
                    updated_at=?,closed_at=CASE
                        WHEN ? IN ('CLOSED','DUST') THEN ?
                        ELSE closed_at END
                WHERE position_id=?
                """,
                (
                    canonical_decimal(remaining),
                    canonical_decimal(
                        Decimal("0") if dust > 0 else remaining
                    ),
                    canonical_decimal(dust),
                    canonical_decimal(exit_value),
                    canonical_decimal(exit_fees),
                    canonical_decimal(pnl),
                    position_state,
                    "authoritative-order-attempt-balance-repair",
                    ts,
                    position_state,
                    ts,
                    str(position_id),
                ),
            )
            conn.execute(
                """
                UPDATE live_strategy_intents SET state=?,
                    filled_shares_text=?,average_price_text=?,fee_text=?,
                    remaining_shares_text=?,final_at=?,updated_at=?
                WHERE intent_id=?
                """,
                (
                    final_intent_state,
                    canonical_decimal(matched_shares),
                    canonical_decimal(average_price),
                    canonical_decimal(verified_fill_fees),
                    canonical_decimal(remaining),
                    ts,
                    ts,
                    str(intent_id),
                ),
            )
            if position_state in {"CLOSED", "DUST"}:
                conn.execute(
                    """
                    UPDATE live_strategy_deals SET state=?,
                        total_fees_text=?,realized_pnl_text=?,
                        final_reason=?,
                        closed_at=CASE WHEN ? IN ('CLOSED','DUST') THEN ?
                            ELSE closed_at END,updated_at=?
                    WHERE event_id=?
                    """,
                    (
                        position_state,
                        canonical_decimal(
                            (decimal_value(position["entry_fees_text"])
                             or Decimal("0")) + exit_fees
                        ),
                        canonical_decimal(pnl),
                        purpose,
                        position_state,
                        ts,
                        ts,
                        str(position["event_id"]),
                    ),
                )
                conn.execute(
                    "UPDATE live_event_states SET status=?,updated_at=? "
                    "WHERE event_id=?",
                    (position_state, ts, str(position["event_id"])),
                )
            updated = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?",
                (str(position_id),),
            ).fetchone()
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts,
                    actor,
                    "authoritative_exit_state_rebuilt",
                    "ok",
                    "MATCHED_EXIT_BALANCE_CONFIRMED",
                    json.dumps(
                        sanitize({
                            "position_id": position_id,
                            "intent_id": intent_id,
                            "before": before,
                            "after": row_to_dict(updated) or {},
                            "evidence": evidence,
                        }),
                        sort_keys=True,
                    ),
                ),
            )
            conn.commit()
        return row_to_dict(updated) or {}

    def matched_exit_attempt_evidence(
        self, intent_id: str
    ) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_order_attempts WHERE intent_id=? "
                "AND operation='CREATE_ORDER' AND phase='RESULT' "
                "AND success=1 ORDER BY occurred_at DESC,record_id DESC LIMIT 1",
                (str(intent_id),),
            ).fetchone()
        item = row_to_dict(row)
        if not item:
            return None
        for key in ("normalized_json", "response_json", "request_json"):
            try:
                item[key.removesuffix("_json")] = json.loads(
                    item.get(key) or "{}"
                )
            except (TypeError, ValueError):
                item[key.removesuffix("_json")] = {}
        return item

    def record_authoritative_auto_repair(
        self,
        *,
        actor: str,
        position_id: str,
        reason: str,
        before: dict[str, Any],
        after: dict[str, Any],
        evidence: dict[str, Any],
    ) -> int:
        ts = now_iso()
        details = sanitize({
            "position_id": position_id,
            "before": before,
            "after": after,
            "authoritative_evidence": evidence,
        })
        cutoff = (
            datetime.now(timezone.utc).replace(microsecond=0)
            - timedelta(days=1)
        ).isoformat()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "authoritative_exit_auto_repair", "ok", reason,
                    json.dumps(details, sort_keys=True),
                ),
            )
            audit_id = int(cursor.lastrowid)
            conn.commit()

            # The 24h count only feeds a telemetry state value. Run it after
            # the write lock is released (and served by
            # idx_live_audit_log_action_time) so a cold index never stalls
            # every other writer behind BEGIN IMMEDIATE.
            count_24h = int(conn.execute(
                "SELECT COUNT(*) FROM live_audit_log "
                "WHERE action='authoritative_exit_auto_repair' "
                "AND occurred_at>=?",
                (cutoff,),
            ).fetchone()[0])
            conn.execute("BEGIN IMMEDIATE")
            self.base.set_states_on_connection(conn, {
                "auto_repair_last_at": ts,
                "auto_repair_count_24h": str(count_24h),
            }, actor)
            conn.commit()
        return audit_id

    def latest_persisted_trade(self) -> dict[str, Any] | None:
        """Newest account trade this DB can prove it already holds.

        Bootstraps the reconciliation trade watermark, so it must only consider
        fills that carry a real remote Trade ID -- locally synthesised fill ids
        are not evidence of anything having been read from the account feed.
        """
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT remote_trade_id,matched_at FROM live_strategy_fills "
                "WHERE remote_trade_id IS NOT NULL AND remote_trade_id <> '' "
                "AND matched_at IS NOT NULL AND matched_at <> '' "
                "ORDER BY matched_at DESC LIMIT 1"
            ).fetchone()
        return row_to_dict(row)

    def known_remote_trade_ids(self, trade_ids: Iterable[str]) -> set[str]:
        """Which of these Trade IDs are already persisted as fills."""
        ids = tuple(dict.fromkeys(str(item) for item in trade_ids if str(item)))
        if not ids:
            return set()
        known: set[str] = set()
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            with self.base.connect() as conn:
                rows = conn.execute(
                    "SELECT remote_trade_id FROM live_strategy_fills "
                    f"WHERE remote_trade_id IN ({placeholders})",
                    chunk,
                ).fetchall()
            known.update(str(row["remote_trade_id"]) for row in rows)
        return known

    MAKER_CHILD_FEE_SOURCE = "maker_child_fee_not_reported"

    def exit_intents_with_maker_fill_drift(
        self, *, since: str, limit: int = 200
    ) -> dict[str, dict[str, Any]]:
        """Exits carrying a maker-child fill that was never applied to the position.

        Full-history trade reads used to re-offer every maker child on every
        run, which incidentally retried any exit repair that had been skipped.
        Windowed reads cannot do that, so the retry is derived from the local
        fills instead.

        Deliberately narrow: only intents with at least one maker-child-sourced
        fill qualify, which is exactly the set the old refetch could retry.
        Taker fills are owned by the main reconciliation path and must not be
        pulled into the maker repair. The SQL sum ignores fill_summary()'s
        duplicate collapsing, so this over-selects; the caller re-checks with
        fill_summary() and skips intents that are already applied.
        """
        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT i.* FROM live_strategy_intents AS i
                WHERE UPPER(COALESCE(i.action,'')) IN ('EXIT','TP')
                  AND EXISTS (
                      SELECT 1 FROM live_strategy_fills AS f
                      WHERE f.intent_id = i.intent_id
                        AND f.created_at >= ?
                        AND f.fee_source = ?
                  )
                  AND (
                      SELECT SUM(CAST(COALESCE(f2.shares_text,'0') AS REAL))
                      FROM live_strategy_fills AS f2
                      WHERE f2.intent_id = i.intent_id
                  ) > CAST(COALESCE(i.filled_shares_text,'0') AS REAL) + 1e-9
                LIMIT ?
                """,
                (str(since), self.MAKER_CHILD_FEE_SOURCE, int(limit)),
            ).fetchall()
        return {
            str(row["intent_id"]): row_to_dict(row) or {}
            for row in rows
        }

    def intents_by_remote_orders(
        self, remote_order_ids: Iterable[str]
    ) -> dict[str, dict[str, Any]]:
        """Load remote-order intent identities with one SQLite connection."""
        order_ids = tuple(dict.fromkeys(
            str(order_id) for order_id in remote_order_ids if str(order_id)
        ))
        if not order_ids:
            return {}
        placeholders = ",".join("?" for _ in order_ids)
        with self.base.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM live_strategy_intents WHERE remote_order_id IN ({placeholders})",
                order_ids,
            ).fetchall()
        return {
            str(row["remote_order_id"]): row_to_dict(row) or {}
            for row in rows
        }

    def position_for_token(self, token_id: str) -> dict[str, Any] | None:
        with self.base.connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE token_id=? ORDER BY created_at DESC LIMIT 1",
                (token_id,),
            ).fetchone()
        return row_to_dict(row)

    def reconcile_remote_position(
        self,
        *,
        event_id: str,
        condition_id: str,
        token_id: str,
        outcome: str,
        remote_shares: Decimal,
        average_price: Decimal,
        source: str = "account_reconciliation",
    ) -> tuple[dict[str, Any], bool]:
        """Apply positive remote account truth; returns (position, changed)."""
        ts = now_iso()
        position_id = stable_id("position", event_id)
        changed = False
        before: dict[str, Any] = {}
        change_kind = ""
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE token_id=? ORDER BY created_at DESC LIMIT 1",
                (token_id,),
            ).fetchone()
            if existing is None:
                changed = True
                change_kind = "REMOTE_POSITION_CREATED"
                conn.execute(
                    """
                    INSERT INTO live_event_states(
                        event_id,condition_id,status,locked_side,locked_token_id,lock_reason,
                        locked_at,updated_at
                    ) VALUES(?,?,'RECOVERED_REMOTE_POSITION',?,?,?, ?,?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        status='RECOVERED_REMOTE_POSITION',updated_at=excluded.updated_at
                    """,
                    (event_id, condition_id, outcome, token_id, source, ts, ts),
                )
                cost = remote_shares * average_price
                conn.execute(
                    """
                    INSERT INTO live_strategy_positions(
                        position_id,event_id,condition_id,token_id,outcome,state,
                        acquired_shares_text,remaining_shares_text,sellable_shares_text,
                        average_entry_price_text,cost_all_in_text,created_at,updated_at
                    ) VALUES(?,?,?,?,?,'OPEN',?,?,?,?,?,?,?)
                    """,
                    (
                        position_id,event_id,condition_id,token_id,outcome,
                        canonical_decimal(remote_shares),canonical_decimal(remote_shares),
                        canonical_decimal(remote_shares),canonical_decimal(average_price),
                        canonical_decimal(cost),ts,ts,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO live_strategy_deals(
                        deal_id,event_id,position_id,state,outcome,total_fees_text,
                        realized_pnl_text,final_reason,opened_at,created_at,updated_at
                    ) VALUES(?,?,?,'OPEN',?,'0','0','RECOVERED_REMOTE_POSITION',?,?,?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        position_id=excluded.position_id,state='OPEN',updated_at=excluded.updated_at
                    """,
                    (stable_id("deal", event_id),event_id,position_id,outcome,ts,ts,ts),
                )
            else:
                position_id = str(existing["position_id"])
                before = row_to_dict(existing) or {}
                local = decimal_value(existing["remaining_shares_text"]) or Decimal("0")
                local_sellable = (
                    decimal_value(existing["sellable_shares_text"])
                    or Decimal("0")
                )

                if local != remote_shares:
                    changed = True
                    change_kind = "REMAINING_AND_SELLABLE_CHANGED"
                    acquired = max(
                        decimal_value(existing["acquired_shares_text"]) or Decimal("0"),
                        remote_shares,
                    )
                    conn.execute(
                        """
                        UPDATE live_strategy_positions SET
                            acquired_shares_text=?,remaining_shares_text=?,sellable_shares_text=?,
                            dust_shares_text='0',average_entry_price_text=?,
                            state=CASE
                                WHEN state='QUARANTINED' THEN 'QUARANTINED'
                                WHEN stop_stage>=1 THEN 'EXITING'
                                ELSE 'OPEN'
                            END,
                            updated_at=?
                        WHERE position_id=?
                        """,
                        (
                            canonical_decimal(acquired),canonical_decimal(remote_shares),
                            canonical_decimal(remote_shares),canonical_decimal(average_price),
                            ts,position_id,
                        ),
                    )
                elif local_sellable != remote_shares:
                    changed = True
                    change_kind = "SELLABLE_VISIBILITY_CHANGED"
                    # Same financial position, but remote account truth now
                    # confirms that the tokens are visible for SELL.
                    conn.execute(
                        """
                        UPDATE live_strategy_positions
                        SET sellable_shares_text=?,
                            updated_at=?
                        WHERE position_id=?
                        """,
                        (
                            canonical_decimal(remote_shares),
                            ts,
                            position_id,
                        ),
                    )
            row = conn.execute(
                "SELECT * FROM live_strategy_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            conn.commit()
        after = row_to_dict(row) or {}
        if changed:
            self.timeline(
                severity="CRITICAL", category="RECONCILIATION", component="reconciliation",
                source=source, event_id=event_id, condition_id=condition_id,
                token_id=token_id, side=outcome, deal_id=stable_id("deal", event_id),
                requested_action="APPLY_REMOTE_POSITION_TRUTH",
                reason_code="REMOTE_POSITION_CORRECTION", result_status="CORRECTED",
                remaining_shares_text=canonical_decimal(remote_shares),
                average_price_text=canonical_decimal(average_price),
                parameters_json={
                    "change_kind": change_kind,
                    "source": source,
                    "before": {
                        "state": before.get("state"),
                        "remaining_shares_text": before.get(
                            "remaining_shares_text"
                        ),
                        "sellable_shares_text": before.get(
                            "sellable_shares_text"
                        ),
                        "average_entry_price_text": before.get(
                            "average_entry_price_text"
                        ),
                        "updated_at": before.get("updated_at"),
                    },
                    "remote": {
                        "shares_text": canonical_decimal(remote_shares),
                        "average_price_text": canonical_decimal(average_price),
                    },
                    "after": {
                        "state": after.get("state"),
                        "remaining_shares_text": after.get(
                            "remaining_shares_text"
                        ),
                        "sellable_shares_text": after.get(
                            "sellable_shares_text"
                        ),
                        "average_entry_price_text": after.get(
                            "average_entry_price_text"
                        ),
                        "updated_at": after.get("updated_at"),
                    },
                    "remaining_delta_text": canonical_decimal(
                        remote_shares
                        - (
                            decimal_value(before.get("remaining_shares_text"))
                            or Decimal("0")
                        )
                    ),
                    "sellable_delta_text": canonical_decimal(
                        remote_shares
                        - (
                            decimal_value(before.get("sellable_shares_text"))
                            or Decimal("0")
                        )
                    ),
                },
            )
        return row_to_dict(row) or {}, changed

    def set_reconciliation_state(
        self,
        *,
        ready: bool,
        reason: str,
        actor: str,
        auto_recoverable: bool = False,
        run_id: str | int | None = None,
        finished_at: str | None = None,
    ) -> None:
        completed_at = finished_at or now_iso()
        if not ready:
            self.acquire_pause(
                actor=actor,
                reason=reason,
                owner="RECONCILIATION",
                source_reconciliation_run_id=run_id,
            )

        values = {
            "reconciliation_readiness": "READY" if ready else "NOT_READY",
            "reconciliation_block_reason": "" if ready else reason,
            "live_blocked_by_reconciliation": "false" if ready else "true",
            "last_reconciliation_run_id": str(run_id or ""),
            "last_reconciliation_finished_at": completed_at,
        }
        if ready:
            values["last_successful_reconciliation_at"] = completed_at

        # Recovery sees all reconciliation flags and evidence as one snapshot.
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.base.set_states_on_connection(conn, values, actor)
            conn.commit()

        if ready and run_id is not None:
            self.reclassify_transient_reconciliation_failure(
                actor=actor,
                reconciliation_run_id=run_id,
                clean_finished_at=completed_at,
            )
            self.promote_repairable_pause(
                actor=actor,
                reconciliation_run_id=run_id,
                clean_finished_at=completed_at,
            )

    def unresolved_intents(self) -> list[dict[str, Any]]:
        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM live_strategy_intents
                WHERE state NOT IN ('FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED','REJECTED','FAILED','SETTLED','REDEEMED')
                ORDER BY created_at
                """
            ).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def entry_blocking_intents(self) -> list[dict[str, Any]]:
        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT i.* FROM live_strategy_intents AS i
                LEFT JOIN live_strategy_positions AS p
                  ON p.position_id=i.position_id
                WHERE i.state NOT IN (
                    'FILLED','PARTIAL_FINAL','ZERO_FILL','CANCELED','REJECTED',
                    'FAILED','SETTLED','REDEEMED'
                )
                  AND COALESCE(p.state,'') != 'QUARANTINED'
                  AND NOT EXISTS (
                    SELECT 1 FROM live_quarantines AS q
                    WHERE q.status='OPEN'
                      AND (
                        (q.event_id IS NOT NULL AND q.event_id=i.event_id)
                        OR (q.token_id IS NOT NULL AND q.token_id=i.token_id)
                      )
                  )
                ORDER BY i.created_at
                """
            ).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def fast_reconciliation_intents(self) -> list[dict[str, Any]]:
        return self.entry_blocking_intents()

    def timeline(self, **event: Any) -> int:
        columns = [
            "occurred_at", "severity", "category", "component", "source",
            "event_id", "condition_id", "token_id", "side", "rule_id", "deal_id",
            "correlation_id", "intent_id", "order_id", "fill_id", "transaction_hash",
            "requested_action", "reason_code", "previous_state", "new_state",
            "result_status", "requested_amount_text", "requested_shares_text",
            "filled_shares_text", "average_price_text", "fees_text",
            "remaining_shares_text", "pnl_text", "retry_count", "parameters_json",
            "error_code", "error_message",
        ]
        safe = sanitize(event)
        defaults = {
            "occurred_at": now_iso(), "severity": "INFO", "category": "SYSTEM",
            "component": "strategy", "source": "system", "result_status": "INFO",
            "retry_count": 0, "parameters_json": "{}",
        }
        values = {**defaults, **safe}
        parameters = values.get("parameters_json")
        if not isinstance(parameters, str):
            values["parameters_json"] = json.dumps(parameters or {}, ensure_ascii=False, sort_keys=True)
        placeholders = ",".join("?" for _ in columns)
        with self.base.connect() as conn:
            cursor = conn.execute(
                f"INSERT INTO live_audit_timeline({','.join(columns)}) VALUES({placeholders})",
                tuple(values.get(column) for column in columns),
            )
            conn.commit()
        return int(cursor.lastrowid)

    def list_timeline(
        self,
        *,
        limit: int = 100,
        before_id: int | None = None,
        filters: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        for key in (
            "severity", "category", "event_id", "side", "deal_id", "order_id",
            "result_status", "reason_code",
        ):
            value = (filters or {}).get(key)
            if value:
                clauses.append(f"{key} = ?")
                params.append(value)
        from_time = (filters or {}).get("from_time")
        to_time = (filters or {}).get("to_time")
        if from_time:
            clauses.append("occurred_at >= ?")
            params.append(from_time)
        if to_time:
            clauses.append("occurred_at <= ?")
            params.append(to_time)
        search = (filters or {}).get("search")
        if search:
            clauses.append(
                "(reason_code LIKE ? OR error_message LIKE ? OR parameters_json LIKE ? OR intent_id LIKE ?)"
            )
            needle = f"%{search}%"
            params.extend([needle, needle, needle, needle])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self.base.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM live_audit_timeline {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    @staticmethod
    def _alert_fingerprint(
        alert_type: str,
        reason_code: str,
        entity_type: str,
        entity_id: str,
    ) -> str:
        return stable_id(
            "alert",
            f"{alert_type}:{reason_code}:{entity_type}:{entity_id}",
        )

    def alert(
        self,
        *,
        alert_type: str,
        severity: str,
        reason_code: str,
        message: str,
        entity_type: str = "",
        entity_id: str = "",
    ) -> int:
        fingerprint = self._alert_fingerprint(
            alert_type, reason_code, entity_type, entity_id
        )
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM live_alerts WHERE fingerprint=? "
                "ORDER BY active DESC,id DESC LIMIT 1",
                (fingerprint,),
            ).fetchone()
            if existing and int(existing["active"]):
                conn.execute(
                    "UPDATE live_alerts SET last_seen_at=?,"
                    "occurrence_count=occurrence_count+1,severity=?,"
                    "message=?,status='OPEN' WHERE id=?",
                    (ts, severity, message, existing["id"]),
                )
                alert_id = int(existing["id"])
            elif existing:
                conn.execute(
                    """
                    UPDATE live_alerts SET active=1,status='OPEN',
                        last_seen_at=?,occurrence_count=occurrence_count+1,
                        recurrence_count=recurrence_count+1,reopened_at=?,
                        resolved_at=NULL,resolution_reason=NULL,
                        acknowledged_at=NULL,acknowledged_by=NULL,
                        severity=?,message=?,notification_status='PENDING',
                        notification_attempts=0,notification_sent_at=NULL,
                        notification_last_error=NULL
                    WHERE id=?
                    """,
                    (ts, ts, severity, message, existing["id"]),
                )
                alert_id = int(existing["id"])
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO live_alerts(
                        fingerprint,severity,alert_type,reason_code,
                        entity_type,entity_id,message,active,status,
                        first_seen_at,last_seen_at
                    ) VALUES(?,?,?,?,?,?,?,1,'OPEN',?,?)
                    """,
                    (
                        fingerprint, severity, alert_type, reason_code,
                        entity_type, entity_id, message, ts, ts,
                    ),
                )
                alert_id = int(cursor.lastrowid)
            conn.commit()
        return alert_id

    def resolve_alert(
        self,
        *,
        alert_type: str,
        reason_code: str,
        entity_type: str = "",
        entity_id: str = "",
        actor: str,
        resolution_reason: str,
    ) -> dict[str, Any] | None:
        fingerprint = self._alert_fingerprint(
            alert_type, reason_code, entity_type, entity_id
        )
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_alerts WHERE fingerprint=? AND active=1",
                (fingerprint,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            conn.execute(
                "UPDATE live_alerts SET active=0,status='RESOLVED',"
                "resolved_at=?,resolution_reason=?,last_seen_at=? "
                "WHERE id=? AND active=1",
                (ts, resolution_reason, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM live_alerts WHERE id=?", (row["id"],)
            ).fetchone()
            conn.commit()
        self.timeline(
            severity="INFO", category="ALERT",
            component="alert_lifecycle", source=actor,
            requested_action="RESOLVE_ALERT",
            reason_code=str(row["reason_code"]),
            new_state="RESOLVED", result_status="RESOLVED",
            parameters_json={
                "alert_id": int(row["id"]),
                "resolution_reason": resolution_reason,
            },
        )
        return row_to_dict(updated) or {}

    def acknowledge_alert(self, alert_id: int, actor: str) -> dict[str, Any]:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE live_alerts SET active=0,status='ACKNOWLEDGED',"
                "acknowledged_at=?,acknowledged_by=? "
                "WHERE id=? AND active=1",
                (ts, actor, alert_id),
            )
            row = conn.execute(
                "SELECT * FROM live_alerts WHERE id=?", (alert_id,)
            ).fetchone()
            conn.commit()
        if row is None:
            raise KeyError(alert_id)
        self.timeline(
            severity="INFO", category="ALERT", component="ui", source=actor,
            requested_action="ACKNOWLEDGE_ALERT",
            reason_code=str(row["reason_code"]),
            new_state="ACKNOWLEDGED", result_status="ACK",
            parameters_json={"alert_id": alert_id},
        )
        return row_to_dict(row) or {}

    def critical_email_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return unsent operator-action email payloads without sending them."""
        pause = self.pause_record()
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_alerts WHERE active=1 AND status='OPEN' "
                "AND alert_type='OPERATOR_ACTION_WATCHDOG' "
                "AND severity='CRITICAL' AND notification_status IN "
                "('PENDING','FAILED') AND notification_attempts<3 "
                "ORDER BY first_seen_at LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [
            {
                "alert_id": int(row["id"]),
                "subject": (
                    f"[CRITICAL ACTION] Polymarket — {row['reason_code']}"
                ),
                "text": (
                    "[CRITICAL ACTION]\n\n"
                    f"Timestamp: {row['last_seen_at']}\n"
                    "Environment: LIVE\n"
                    f"Incident scope: {pause.get('incident_scope', 'GLOBAL')}\n"
                    f"What happened: {row['message']}\n"
                    f"Affected object: {row['entity_type']}:{row['entity_id']}\n"
                    "Trading impact: new entries are blocked\n"
                    f"Global trading halted: {pause.get('pause_entries', True)}\n"
                    "Current authoritative state: "
                    f"{pause.get('pause_state', 'UNKNOWN')}\n"
                    "Operator action: "
                    f"{pause.get('operator_action_reason') or 'review and decide safe recovery'}\n"
                    f"Relevant IDs: alert_id={row['id']} "
                    f"fingerprint={row['fingerprint']}\n"
                    "Current safety state: "
                    f"owner={pause.get('pause_owner', 'UNKNOWN')} "
                    f"release_policy={pause.get('release_policy', 'UNKNOWN')}\n"
                ),
                "message_id": (
                    f"<critical-alert-{row['id']}-"
                    f"{int(row['recurrence_count'] or 0)}@polymarket-live>"
                ),
                "notification_status": str(row["notification_status"]),
                "notification_attempts": int(
                    row["notification_attempts"] or 0
                ),
            }
            for row in rows
        ]

    def record_alert_notification_result(
        self,
        alert_id: int,
        *,
        sent: bool,
        error: str = "",
        actor: str,
    ) -> dict[str, Any]:
        ts = now_iso()
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE live_alerts SET notification_status=?,"
                "notification_attempts=notification_attempts+1,"
                "notification_sent_at=?,notification_last_error=? "
                "WHERE id=? AND active=1 AND status='OPEN'",
                (
                    "SENT" if sent else "FAILED",
                    ts if sent else None,
                    None if sent else str(error)[:500],
                    int(alert_id),
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                raise KeyError(alert_id)
            row = conn.execute(
                "SELECT * FROM live_alerts WHERE id=?", (int(alert_id),)
            ).fetchone()
            conn.execute(
                "INSERT INTO live_audit_log "
                "(occurred_at,actor,action,status,reason,details_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    ts, actor, "critical_alert_notification",
                    "ok" if sent else "error",
                    str(row["reason_code"]),
                    json.dumps({
                        "alert_id": int(alert_id),
                        "notification_status": (
                            "SENT" if sent else "FAILED"
                        ),
                        "error": str(error)[:500],
                    }, sort_keys=True),
                ),
            )
            conn.commit()
        return row_to_dict(row) or {}

    def normalize_legacy_alert_lifecycle(
        self, *, actor: str, now: datetime | None = None
    ) -> int:
        """Resolve pre-lifecycle alerts once so current state can re-open them."""
        observed_now = now or datetime.now(timezone.utc)
        ts = observed_now.isoformat()
        marker_key = "alert_lifecycle_legacy_normalized"
        with self.base.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            marker_row = conn.execute(
                "SELECT value FROM live_system_state WHERE key=?",
                (marker_key,),
            ).fetchone()
            if marker_row and str(marker_row["value"]).lower() == "true":
                conn.rollback()
                return 0
            cursor = conn.execute(
                "UPDATE live_alerts SET active=0,status='RESOLVED',"
                "resolved_at=?,resolution_reason=? "
                "WHERE active=1 AND status='OPEN'",
                (ts, "LIFECYCLE_MIGRATION_REEVALUATE_CURRENT_STATE"),
            )
            count = int(cursor.rowcount)
            self.base.set_states_on_connection(
                conn, {marker_key: "true"}, actor
            )
            conn.commit()
        self.base.audit(
            actor, "normalize_legacy_alert_lifecycle", "ok",
            "LIFECYCLE_MIGRATION_REEVALUATE_CURRENT_STATE",
            {"resolved_count": count},
        )
        return count

    def watchdog_reconciliation(
        self,
        *,
        actor: str = "reconciliation_watchdog",
        threshold_seconds: float = 300.0,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        observed_now = now or datetime.now(timezone.utc)
        last_success = self.base.get_state(
            "last_successful_reconciliation_at", ""
        )
        try:
            completed = datetime.fromisoformat(
                str(last_success).replace("Z", "+00:00")
            )
            if completed.tzinfo is None:
                completed = completed.replace(tzinfo=timezone.utc)
            age_seconds = max(
                0.0, (observed_now - completed).total_seconds()
            )
        except (TypeError, ValueError):
            age_seconds = float("inf")
        alert_type = "RECONCILIATION_WATCHDOG"
        reason_code = "RECONCILIATION_STALE_OVER_5M"
        if age_seconds > float(threshold_seconds):
            fingerprint = self._alert_fingerprint(
                alert_type, reason_code, "GLOBAL", "RECONCILIATION"
            )
            with self.base.connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM live_alerts WHERE fingerprint=? "
                    "AND active=1 AND status='OPEN'",
                    (fingerprint,),
                ).fetchone()
            if existing is not None:
                return row_to_dict(existing) or {}
            global_halt = self.base.get_state(
                "global_entry_halt_required", "false"
            ).lower() == "true"
            alert_id = self.alert(
                alert_type=alert_type,
                severity="WARNING" if global_halt else "CRITICAL",
                reason_code=reason_code,
                message=(
                    "Reconciliation health is stale; "
                    f"last_success_age_seconds={age_seconds}; "
                    f"global_hard_stop={global_halt}"
                ),
                entity_type="GLOBAL",
                entity_id="RECONCILIATION",
            )
            return next(
                (row for row in self.active_alerts()
                 if int(row["id"]) == alert_id),
                None,
            )
        return self.resolve_alert(
            alert_type=alert_type,
            reason_code=reason_code,
            entity_type="GLOBAL",
            entity_id="RECONCILIATION",
            actor=actor,
            resolution_reason="RECONCILIATION_FRESH",
        )

    def watchdog_operator_action(
        self,
        *,
        actor: str = "alert_watchdog",
        threshold_seconds: float = 0.0,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        observed_now = now or datetime.now(timezone.utc)
        pause = self.pause_record()
        try:
            acquired = datetime.fromisoformat(
                str(pause.get("pause_acquired_at") or "").replace(
                    "Z", "+00:00"
                )
            )
            if acquired.tzinfo is None:
                acquired = acquired.replace(tzinfo=timezone.utc)
            age_seconds = max(
                0.0, (observed_now - acquired).total_seconds()
            )
        except (TypeError, ValueError):
            # Unknown acquisition time must not suppress the alert forever.
            age_seconds = float(threshold_seconds)
        action_required = (
            str(pause.get("operator_action_required", "false")).lower()
            == "true"
            or str(pause.get("release_policy") or "")
            == ReleasePolicy.MANUAL_ONLY
        )
        alert_type = "OPERATOR_ACTION_WATCHDOG"
        reason_code = "OPERATOR_ACTION_REQUIRED"
        if (
            bool(pause.get("pause_entries"))
            and action_required
            and age_seconds >= float(threshold_seconds)
        ):
            fingerprint = self._alert_fingerprint(
                alert_type, reason_code, "GLOBAL", "ENTRY_GATE"
            )
            with self.base.connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM live_alerts WHERE fingerprint=? "
                    "AND active=1 AND status='OPEN'",
                    (fingerprint,),
                ).fetchone()
            if existing is not None:
                return row_to_dict(existing) or {}
            reason = str(
                pause.get("operator_action_reason")
                or pause.get("pause_cause")
                or "UNKNOWN"
            )
            alert_id = self.alert(
                alert_type=alert_type,
                severity="CRITICAL",
                reason_code=reason_code,
                message=(
                    "[CRITICAL ACTION] Trading is blocked pending operator "
                    f"action; age_seconds={int(age_seconds)}; reason={reason}"
                ),
                entity_type="GLOBAL",
                entity_id="ENTRY_GATE",
            )
            return next(
                (
                    row for row in self.active_alerts()
                    if int(row["id"]) == alert_id
                ),
                None,
            )
        return self.resolve_alert(
            alert_type=alert_type,
            reason_code=reason_code,
            entity_type="GLOBAL",
            entity_id="ENTRY_GATE",
            actor=actor,
            resolution_reason="OPERATOR_ACTION_NO_LONGER_REQUIRED",
        )

    def active_alerts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_alerts WHERE active=1 AND status='OPEN' "
                "ORDER BY CASE severity WHEN 'CRITICAL' THEN 0 "
                "WHEN 'ERROR' THEN 1 WHEN 'WARNING' THEN 2 ELSE 3 END,"
                "last_seen_at DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def alert_history(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_alerts ORDER BY last_seen_at DESC LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [row_to_dict(row) or {} for row in rows]

    def alert_lifecycle_summary(self) -> dict[str, Any]:
        with self.base.connect() as conn:
            rows = conn.execute(
                "SELECT status,severity,COUNT(*) AS count "
                "FROM live_alerts GROUP BY status,severity"
            ).fetchall()
            oldest = conn.execute(
                "SELECT first_seen_at FROM live_alerts "
                "WHERE active=1 AND status='OPEN' "
                "ORDER BY first_seen_at LIMIT 1"
            ).fetchone()
        counts: dict[str, int] = {}
        for row in rows:
            key = (
                f"{str(row['status']).lower()}_"
                f"{str(row['severity']).lower()}"
            )
            counts[key] = int(row["count"])
        return {
            "counts": counts,
            "oldest_open_at": (
                str(oldest["first_seen_at"]) if oldest else None
            ),
        }

    def daily_pnl(self) -> Decimal:
        today = datetime.now(timezone.utc).date().isoformat()
        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT realized_pnl_text FROM live_strategy_positions
                WHERE substr(COALESCE(closed_at, updated_at),1,10)=?
                """,
                (today,),
            ).fetchall()
        return sum(
            (decimal_value(row["realized_pnl_text"]) or Decimal("0") for row in rows),
            Decimal("0"),
        )

    def strategy_status(self) -> dict[str, Any]:
        positions = self.active_positions()
        with self.base.connect() as conn:
            event = conn.execute(
                "SELECT * FROM live_event_states ORDER BY locked_at DESC LIMIT 1"
            ).fetchone()
            alerts = conn.execute(
                "SELECT COUNT(*) FROM live_alerts WHERE active=1"
            ).fetchone()[0]
            archive = conn.execute(
                "SELECT * FROM live_archive_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        alert_lifecycle = self.alert_lifecycle_summary()
        critical_email_outbox = self.critical_email_outbox()
        return {
            "pause_entries": self.pause_entries(),
            "pause_owner": self.base.get_state("pause_owner", "NONE"),
            "pause_reason": self.base.get_state("pause_reason", ""),
            "pause_auto_recoverable": self.base.get_state(
                "pause_auto_recoverable", "false"
            ).lower() == "true",
            "canary_armed": self.base.get_state("canary_armed", "false").lower() == "true",
            "canary_consumed": self.base.get_state("canary_consumed", "false").lower() == "true",
            "readiness": (
                "READY" if self.base.get_state("strategy_readiness", "NOT_READY") == "READY"
                and self.base.get_state("reconciliation_readiness", "NOT_READY") == "READY"
                else "NOT_READY"
            ),
            "block_reason": (
                self.base.get_state("strategy_block_reason", "UNKNOWN")
                if self.base.get_state("strategy_readiness", "NOT_READY") != "READY"
                else self.base.get_state("reconciliation_block_reason", "UNKNOWN")
            ),
            "market_data_readiness": self.base.get_state("strategy_readiness", "NOT_READY"),
            "reconciliation_readiness": self.base.get_state("reconciliation_readiness", "NOT_READY"),
            "event": row_to_dict(event),
            "positions": positions,
            "exposure_text": canonical_decimal(self.exposure()),
            "daily_pnl_text": canonical_decimal(self.daily_pnl()),
            "active_alerts": int(alerts),
            "alert_lifecycle": alert_lifecycle,
            "critical_email_pending": len(critical_email_outbox),
            "heartbeat_status": self.base.get_state("order_heartbeat_status", "DISABLED"),
            "last_reconciliation": self.base.get_state("last_successful_reconciliation_at", ""),
            "last_archive": row_to_dict(archive),
        }

    def stop_attempt_state(self, position_id: str) -> dict[str, Any]:
        """Return submitted STOP attempts; local WAITING intents do not count."""
        with self.base.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS attempt_count,
                       MAX(COALESCE(final_at,updated_at,submitted_at)) AS last_attempt_at
                FROM live_strategy_intents
                WHERE position_id=? AND action='EXIT' AND purpose='STOP_066'
                  AND submitted_at IS NOT NULL
                """,
                (position_id,),
            ).fetchone()
        return row_to_dict(row) or {
            "attempt_count": 0,
            "last_attempt_at": None,
        }

    # ------------------------------------------------------------------ #
    # BTC reference (Chainlink) persistence. Called only from the runtime's
    # background BTC writer via asyncio.to_thread, never from the hot path.
    # ------------------------------------------------------------------ #
    def upsert_btc_gate_evaluations(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        ts = now_iso()
        with self.base.connect() as conn:
            conn.executemany(
                """
                INSERT INTO live_btc_gate_evaluations(
                    event_id,side,source,reason,observed_at,first_seen_at,last_seen_at,
                    count,trading_state,side_outcome,token_id,mode,open_price_text,
                    current_price_text,current_payload_ts_ms,current_age_ms,delta_usd,
                    directional_delta_usd,first_directional_delta_usd,
                    max_directional_delta_usd,min_directional_delta_usd,
                    remaining_seconds,allowed,would_block,
                    intent_id,created_at,updated_at
                ) VALUES(
                    :event_id,:side,:source,:reason,:first_seen_at,:first_seen_at,
                    :last_seen_at,:count,:trading_state,:side_outcome,:token_id,:mode,
                    :open_price_text,:current_price_text,:current_payload_ts_ms,
                    :current_age_ms,:delta_usd,:directional_delta_usd,
                    :first_directional_delta_usd,:max_directional_delta_usd,:min_directional_delta_usd,
                    :remaining_seconds,:allowed,:would_block,:intent_id,:ts,:ts
                )
                ON CONFLICT(event_id,side,source,reason) DO UPDATE SET
                    last_seen_at=excluded.last_seen_at,
                    count=count+excluded.count,
                    trading_state=excluded.trading_state,
                    side_outcome=excluded.side_outcome,
                    token_id=excluded.token_id,
                    mode=excluded.mode,
                    open_price_text=COALESCE(excluded.open_price_text,open_price_text),
                    current_price_text=excluded.current_price_text,
                    current_payload_ts_ms=excluded.current_payload_ts_ms,
                    current_age_ms=excluded.current_age_ms,
                    delta_usd=excluded.delta_usd,
                    directional_delta_usd=excluded.directional_delta_usd,
                    max_directional_delta_usd=CASE
                        WHEN max_directional_delta_usd IS NULL
                          OR CAST(excluded.max_directional_delta_usd AS REAL)
                             > CAST(max_directional_delta_usd AS REAL)
                        THEN COALESCE(excluded.max_directional_delta_usd,max_directional_delta_usd)
                        ELSE max_directional_delta_usd END,
                    min_directional_delta_usd=CASE
                        WHEN min_directional_delta_usd IS NULL
                          OR CAST(excluded.min_directional_delta_usd AS REAL)
                             < CAST(min_directional_delta_usd AS REAL)
                        THEN COALESCE(excluded.min_directional_delta_usd,min_directional_delta_usd)
                        ELSE min_directional_delta_usd END,
                    remaining_seconds=excluded.remaining_seconds,
                    allowed=excluded.allowed,
                    would_block=excluded.would_block,
                    intent_id=COALESCE(excluded.intent_id,intent_id),
                    updated_at=excluded.updated_at
                """,
                [{**row, "ts": ts} for row in rows],
            )
            conn.commit()
        return len(rows)

    def record_deal_btc_entry(
        self, *, event_id: str, entry_intent_id: str, values: dict[str, Any]
    ) -> bool:
        columns = (
            "btc_open_price_text", "btc_open_tick_ts_ms", "btc_entry_price_text",
            "btc_entry_ts_ms", "btc_entry_age_ms", "btc_entry_directional_delta_usd",
            "btc_gate_reason", "btc_gate_mode", "btc_entry_missing_reason",
            "btc_entry_twap_text",
        )
        with self.base.connect() as conn:
            cursor = conn.execute(
                "UPDATE live_strategy_deals SET "
                + ",".join(f"{column}=?" for column in columns)
                + ",updated_at=? WHERE event_id=? AND entry_intent_id=?",
                (*(values.get(column) for column in columns), now_iso(),
                 event_id, entry_intent_id),
            )
            conn.commit()
        return cursor.rowcount > 0

    def deals_pending_btc_exit(
        self, *, since: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Terminal deals without a BTC exit snapshot, with their exit fills."""
        with self.base.connect() as conn:
            deals = [
                row_to_dict(row) or {}
                for row in conn.execute(
                    """
                    SELECT d.event_id,d.position_id,d.state,d.final_reason,d.outcome,
                           d.closed_at,d.updated_at,d.btc_open_price_text,
                           (SELECT m.raw_market_info FROM live_markets m
                             WHERE m.event_id=d.event_id
                             ORDER BY m.id DESC LIMIT 1) AS raw_market_info
                    FROM live_strategy_deals d
                    WHERE btc_exit_type IS NULL AND btc_exit_missing_reason IS NULL
                      AND state IN ('CLOSED','DUST','RESOLVED_LOSER',
                                    'RESOLVED_WINNER','REDEEM_PENDING')
                      AND updated_at>=?
                    ORDER BY updated_at LIMIT ?
                    """,
                    (since, int(limit)),
                ).fetchall()
            ]
            for deal in deals:
                position_id = deal.get("position_id")
                deal["exit_fills"] = [
                    row_to_dict(row) or {}
                    for row in conn.execute(
                        """
                        SELECT i.purpose,f.matched_at,f.created_at
                        FROM live_strategy_fills f
                        JOIN live_strategy_intents i ON i.intent_id=f.intent_id
                        WHERE i.position_id=? AND i.action IN ('EXIT','TP')
                        """,
                        (position_id,),
                    ).fetchall()
                ] if position_id else []
                deal["exit_intents"] = [
                    row_to_dict(row) or {}
                    for row in conn.execute(
                        """
                        SELECT purpose,final_at,updated_at,filled_shares_text
                        FROM live_strategy_intents
                        WHERE position_id=? AND action IN ('EXIT','TP')
                        """,
                        (position_id,),
                    ).fetchall()
                ] if position_id else []
        return deals

    def record_deal_btc_exit(self, *, event_id: str, values: dict[str, Any]) -> bool:
        columns = (
            "btc_exit_price_text", "btc_exit_ts_ms", "btc_exit_age_ms",
            "btc_exit_directional_delta_usd", "btc_exit_type",
            "btc_exit_missing_reason", "btc_exit_twap_text", "btc_exit_dust_residual",
        )
        with self.base.connect() as conn:
            cursor = conn.execute(
                "UPDATE live_strategy_deals SET "
                + ",".join(f"{column}=?" for column in columns)
                + ",updated_at=? WHERE event_id=? AND btc_exit_type IS NULL "
                "AND btc_exit_missing_reason IS NULL",
                (*(values.get(column) for column in columns), now_iso(), event_id),
            )
            conn.commit()
        return cursor.rowcount > 0

    def record_btc_recheck_results(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Write finished re-check watches onto their evaluation rows.

        A row can be watched once per 0.74 episode. The first result is kept,
        except that a later episode in which the gate would have passed
        replaces one in which it would not. Returns the rows whose evaluation
        row does not exist yet.
        """
        if not rows:
            return []
        unmatched = []
        ts = now_iso()
        with self.base.connect() as conn:
            for row in rows:
                key = (row["event_id"], row["side"], row["source"], row["reason"])
                if conn.execute(
                    "SELECT 1 FROM live_btc_gate_evaluations "
                    "WHERE event_id=? AND side=? AND source=? AND reason=?", key,
                ).fetchone() is None:
                    unmatched.append(row)
                    continue
                conn.execute(
                    """
                    UPDATE live_btc_gate_evaluations SET
                        ask_left_074_at=:ask_left_074_at,
                        delta_crossed_min_while_at_074=:delta_crossed_min_while_at_074,
                        crossed_at=:crossed_at,
                        directional_delta_at_cross=:directional_delta_at_cross,
                        watch_end_reason=:watch_end_reason,
                        watch_ended_at=:watch_ended_at,
                        updated_at=:ts
                    WHERE event_id=:event_id AND side=:side AND source=:source
                      AND reason=:reason
                      AND (watch_end_reason IS NULL
                           OR (delta_crossed_min_while_at_074=0
                               AND :delta_crossed_min_while_at_074=1))
                    """,
                    {**row, "ts": ts},
                )
            conn.commit()
        return unmatched

    def upsert_btc_event_references(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        ts = now_iso()
        with self.base.connect() as conn:
            conn.executemany(
                """
                INSERT INTO live_btc_event_reference(
                    event_id,window_start,open_price_text,open_tick_ts_ms,
                    open_received_at,close_price_text,close_tick_ts_ms,
                    open_twap_text,close_twap_text,close_twap_ts_ms,
                    derived_outcome,derived_outcome_spot,derived_outcome_twap_open,
                    feed_gaps_in_window,feed_stalls_in_window,
                    created_at,updated_at
                ) VALUES(
                    :event_id,:window_start,:open_price_text,:open_tick_ts_ms,
                    :open_received_at,:close_price_text,:close_tick_ts_ms,
                    :open_twap_text,:close_twap_text,:close_twap_ts_ms,
                    :derived_outcome,:derived_outcome_spot,:derived_outcome_twap_open,
                    :feed_gaps_in_window,:feed_stalls_in_window,:ts,:ts
                )
                ON CONFLICT(event_id) DO UPDATE SET
                    open_price_text=COALESCE(excluded.open_price_text,open_price_text),
                    open_tick_ts_ms=COALESCE(excluded.open_tick_ts_ms,open_tick_ts_ms),
                    open_received_at=COALESCE(excluded.open_received_at,open_received_at),
                    close_price_text=COALESCE(excluded.close_price_text,close_price_text),
                    close_tick_ts_ms=COALESCE(excluded.close_tick_ts_ms,close_tick_ts_ms),
                    open_twap_text=COALESCE(excluded.open_twap_text,open_twap_text),
                    close_twap_text=COALESCE(excluded.close_twap_text,close_twap_text),
                    close_twap_ts_ms=COALESCE(excluded.close_twap_ts_ms,close_twap_ts_ms),
                    derived_outcome_spot=CASE WHEN excluded.derived_outcome_spot='UNKNOWN'
                        THEN derived_outcome_spot ELSE excluded.derived_outcome_spot END,
                    derived_outcome_twap_open=CASE
                        WHEN excluded.derived_outcome_twap_open='UNKNOWN'
                        THEN derived_outcome_twap_open
                        ELSE excluded.derived_outcome_twap_open END,
                    derived_outcome=CASE WHEN excluded.derived_outcome='UNKNOWN'
                        THEN derived_outcome ELSE excluded.derived_outcome END,
                    outcome_match=CASE
                        WHEN actual_outcome IS NULL THEN outcome_match
                        WHEN excluded.derived_outcome='UNKNOWN' THEN outcome_match
                        WHEN actual_outcome=excluded.derived_outcome THEN 1 ELSE 0 END,
                    feed_gaps_in_window=MAX(feed_gaps_in_window,excluded.feed_gaps_in_window),
                    feed_stalls_in_window=MAX(feed_stalls_in_window,excluded.feed_stalls_in_window),
                    updated_at=excluded.updated_at
                """,
                [{**row, "ts": ts} for row in rows],
            )
            conn.commit()
        return len(rows)

    def fill_btc_event_actual_outcomes(self, *, limit: int = 200) -> int:
        """Copy authoritative market resolution onto the BTC reference rows."""
        from .btc_reference_feed import side_outcome_map

        with self.base.connect() as conn:
            rows = conn.execute(
                """
                SELECT r.event_id,r.derived_outcome,m.winning_asset_id,
                       m.winning_outcome,m.yes_token_id,m.no_token_id,m.raw_market_info
                FROM live_btc_event_reference r
                JOIN live_markets m ON m.event_id=r.event_id
                WHERE r.actual_outcome IS NULL AND m.market_resolved=1
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            updated = 0
            ts = now_iso()
            for row in rows:
                market = row_to_dict(row) or {}
                actual = None
                label = str(market.get("winning_outcome") or "").strip().upper()
                if label in {"UP", "DOWN"}:
                    actual = label
                else:
                    mapping = side_outcome_map(market) or {}
                    winner = str(market.get("winning_asset_id") or "")
                    if winner and winner == str(market.get("yes_token_id") or ""):
                        actual = mapping.get("YES")
                    elif winner and winner == str(market.get("no_token_id") or ""):
                        actual = mapping.get("NO")
                if actual is None:
                    continue
                derived = str(market.get("derived_outcome") or "UNKNOWN")
                conn.execute(
                    "UPDATE live_btc_event_reference SET actual_outcome=?,outcome_match=?,"
                    "updated_at=? WHERE event_id=?",
                    (actual, None if derived == "UNKNOWN" else int(derived == actual),
                     ts, market["event_id"]),
                )
                updated += 1
            conn.commit()
        return updated
