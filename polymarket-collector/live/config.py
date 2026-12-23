import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable


SECRET_MARKERS = (
    "PRIVATE_KEY", "API_KEY", "API_SECRET", "PASSPHRASE", "AUTHORIZATION",
    "SIGNATURE", "OPERATOR_TOKEN", "SESSION_SECRET", "COOKIE", "CSRF_TOKEN",
)


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None else value.strip()


def _bool_env(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    return raw in {"1", "true", "yes", "on"}


def _decimal_env(name: str, default: str) -> Decimal:
    raw = _env(name, default)
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return Decimal(default)
    return value if value.is_finite() else Decimal(default)


def _optional_decimal_env(name: str) -> Decimal | None:
    raw = _env(name, "")
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return Decimal("NaN")
    return value


def _decimal_tuple_env(name: str, default_csv: str) -> tuple[Decimal, ...]:
    raw = _env(name, default_csv) or default_csv

    def _parse(text: str) -> tuple[Decimal, ...]:
        out: list[Decimal] = []
        for part in text.split(","):
            part = part.strip()
            if not part:
                continue
            value = Decimal(part)
            if not value.is_finite():
                raise InvalidOperation(part)
            out.append(value)
        return tuple(out)

    try:
        parsed = _parse(raw)
    except (InvalidOperation, ValueError):
        parsed = ()
    return parsed or _parse(default_csv)


@dataclass(frozen=True)
class LiveConfig:
    trading_mode: str = "DEMO"
    execution_mode: str = "READ_ONLY"
    environment: str = "LIVE"
    strategy_id: str = "btc-updown-5m"
    strategy_version: str = "strategy-v1"
    provenance_source: str = "TRADER"
    paper_trading_enabled: bool = False
    market_ws_enabled: bool = False
    market_discovery_interval_seconds: int = 5
    paper_taker_fee_rate: Decimal = Decimal("0.07")
    raw_market_ws_payloads_enabled: bool = False
    snapshot_min_interval_seconds: Decimal = Decimal("0.5")
    market_ws_ingress_queue_capacity: int = 32
    snapshot_retention_days: int = 30
    archive_retention_days: int = 365
    archive_bucket: str = ""
    archive_prefix: str = "polymarket-live/snapshots"
    live_module_enabled: bool = False
    live_trading_enabled: bool = False
    live_order_submission_enabled: bool = False
    live_adapter: str = "mock"
    live_kill_switch_default: bool = True
    pause_entries_default: bool = True
    canary_armed: bool = False
    continuous_trading_enabled: bool = False
    # Hold every position to market resolution: no TAKE_PROFIT (0.96), no
    # STOP_066 / EMERGENCY_060 and no invalid-entry liquidation. The operator
    # emergency close still works. The dataclass default keeps the historical
    # exits (tests); from_env defaults to holding (LIVE_HOLD_TO_RESOLUTION).
    hold_to_resolution: bool = False
    # With hold_to_resolution: split_managed_shares (5) of every entry are
    # managed by the historical STOP 0.66 / EMERGENCY 0.60 / TP 0.96 exits;
    # every other share is held to resolution. False = hold all (the
    # default since 2026-12-20: 8 shares, no STOP / TP, all held).
    split_exit_enabled: bool = False
    split_managed_shares: Decimal = Decimal("5")
    canary_event_limit: int = 1
    default_trade_amount_usd: Decimal = Decimal("8")
    max_trade_amount_usd: Decimal = Decimal("8")
    max_total_exposure_usd: Decimal = Decimal("8")
    max_trade_tokens: Decimal = Decimal("8")
    max_open_deals: int = 1
    max_open_orders: int = 2
    max_active_rules: int = 1
    max_daily_realized_loss_usd: Decimal = Decimal("10")
    max_consecutive_failed_orders: int = 3
    max_consecutive_losing_deals: int = 5
    entry_order_type: str = "FAK"
    partial_fills_allowed: bool = True
    strategy_entry_price: Decimal = Decimal("0.74")
    strategy_entry_max_price: Decimal = Decimal("0.76")
    strategy_take_profit_price: Decimal = Decimal("0.96")
    strategy_stop_price: Decimal = Decimal("0.66")
    strategy_emergency_price: Decimal = Decimal("0.60")
    # STOP / EMERGENCY exits are an intentional aggressive market-equivalent
    # liquidation: a FAK SELL with the minimum legal price as its floor. The
    # 0.66 / 0.60 prices above are the *trigger*, never an execution guarantee.
    # If the market is genuinely through the level, exiting fast below it beats
    # holding to settlement/0. Do not raise these min prices to create a soft
    # floor -- there is deliberately no slippage cap on this path.
    strategy_stop_min_price: Decimal = Decimal("0.01")
    strategy_emergency_min_price: Decimal = Decimal("0.01")
    strategy_entry_window_seconds: int = 120
    strategy_entry_cutoff_seconds_before_close: int = 60
    stop_loss_order_type: str = "FAK"
    # NOTE: max_exit_slippage bounds the *rules/dashboard* projection only; it
    # does NOT constrain STOP_066 / EMERGENCY execution (see strategy_stop_min_price).
    max_exit_slippage: Decimal = Decimal("0.05")
    stop_loss_retry_delay_ms: int = 500
    stop_optimistic_submit_enabled: bool = True
    stop_capitulation_enabled: bool = True
    stop_capitulation_seconds_before_close: int = 45
    exit_supervisor_sla_seconds: float = 2.0
    waiting_sellable_sla_seconds: float = 2.0
    # P0 hardening — explicit, env-overridable safety knobs.
    entry_signal_max_age_ms: int = 1500
    entry_order_submit_deadline_ms: int = 2500
    entry_fill_max_adverse_deviation: Decimal = Decimal("0.03")
    exit_supervisor_max_concurrent_book_fetches: int = 4
    exit_supervisor_tick_budget_seconds: float = 3.0
    exit_supervisor_first_eval_sla_seconds: float = 2.0
    exit_supervisor_stop_to_submit_sla_seconds: float = 2.0
    # Critical-frame FIFO: collapse repeat frames for the same (market, trigger
    # type) to the newest one so a volatile book cannot bury a latched SELL
    # behind seconds of stale frames. The cap only ever evicts non-STOP frames.
    critical_frame_coalesce_enabled: bool = True
    critical_frame_max_depth: int = 24
    # Evidence-only STOP capture: a bounded hot-path queue feeding a dedicated
    # writer and a SQLite database separate from live state.
    stop_forensic_capture_enabled: bool = True
    stop_forensic_db_path: str = ""
    stop_forensic_queue_capacity: int = 512
    stop_forensic_batch_size: int = 64
    stop_forensic_max_ladder_levels: int = 32
    stop_forensic_ladder_buffer_multiple: Decimal = Decimal("1.25")
    # Stop-loss exit forensics. Full order-book depth at cross/latch/submit is
    # only persisted when the exit was pathological: fill VWAP below
    # deep_capture_max_vwap, or a zero-fill / reject. The acceptable cutoff only
    # labels the outcome axis (ACCEPTABLE vs BAD_EXIT); it constrains nothing.
    exit_forensic_deep_capture_max_vwap: Decimal = Decimal("0.55")
    exit_forensic_acceptable_min_vwap: Decimal = Decimal("0.60")
    # Entry-liquidity instrumentation (Phase 1: measurement only, no gate).
    # At each entry phase the trader records the bid-side depth of the token it
    # is buying and a simulated exit walk for the position size and buffer
    # multiples of it. Nothing here blocks or delays a BUY.
    entry_liquidity_capture_enabled: bool = True
    # Per-position excursion (lowest bid, worst 5-share sale while BTC is
    # against us, BTC's furthest point against us): a 0.5 s background
    # sampler over RAM, one timeline row per position. Off the BUY path.
    position_excursion_enabled: bool = True
    entry_liquidity_bucket_levels: tuple[Decimal, ...] = (
        Decimal("0.66"), Decimal("0.60"), Decimal("0.55"), Decimal("0.46"),
    )
    entry_liquidity_buffer_multiples: tuple[Decimal, ...] = (
        Decimal("3"), Decimal("4"), Decimal("5"),
    )
    entry_liquidity_deep_capture_max_vwap: Decimal = Decimal("0.60")
    # BTC reference gate (Chainlink BTC/USD via Polymarket RTDS). An extra
    # pre-reservation entry check only; exits never read the BTC feed.
    btc_feed_provider: str = "polybolt"
    btc_feed_stall_seconds: float = 10.0
    btc_open_tick_max_offset_ms: int = 2000
    btc_gate_mode: str = "observe"
    btc_gate_min_delta_usd: Decimal = Decimal("10")
    btc_gate_max_delta_usd: Decimal | None = None
    btc_max_price_age_ms: int = 5000
    require_clean_runtime: bool = True
    approved_git_sha: str = ""
    approved_runtime_hash: str = ""
    redemption_mode: str = "manual"
    adapter_scenario: str = "filled"
    operator_token: str = ""
    login_username: str = "Admin@system.com"
    login_password_hash: str = ""
    session_secret: str = ""
    session_ttl_seconds: int = 0
    login_rate_limit_per_minute: int = 5
    public_base_url: str = "https://live-poly.dvirtechnologies.com"
    live_db_path: str = "/opt/polymarket-btc-live/poly_live.sqlite3"
    trader_socket_path: str = "/run/polymarket/trader.sock"
    backup_dir: str = "/opt/polymarket-btc-live/backups"
    backup_retention_days: int = 7
    backup_max_total_bytes: int = 1_073_741_824
    backup_warning_threshold_percent: int = 80
    clob_host: str = "https://clob.polymarket.com"
    data_api_host: str = "https://data-api.polymarket.com"
    market_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    user_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/user"
    user_ws_enabled: bool = True
    max_market_data_age_seconds: int = 1
    max_user_state_age_seconds: int = 15
    max_reconciliation_age_seconds: int = 30
    reconciliation_interval_seconds: int = 15
    reconciliation_active_interval_seconds: int = 3
    trade_fetch_incremental_enabled: bool = True
    trade_fetch_overlap_seconds: float = 300.0
    trade_fetch_max_pages: int = 25
    trade_fetch_max_trades: int = 2500
    trade_fetch_time_budget_seconds: float = 10.0
    trade_fetch_min_slice_seconds: float = 60.0
    trade_fill_drift_lookback_hours: float = 24.0
    order_heartbeat_interval_seconds: int = 5
    recovery_stability_seconds: float = 4.0
    recovery_detection_debounce_seconds: float = 2.0
    geographic_preflight_ttl_seconds: int = 3600
    profile_address: str = ""
    account_login_type: str = "email"
    signer_address: str = ""
    google_private_key_secret_version: str = "1"
    private_signing_readiness_enabled: bool = False
    funder_address: str = ""
    signature_type: int = 1
    google_project_id: str = ""
    google_secret_prefix: str = ""

    @classmethod
    def from_env(cls) -> "LiveConfig":
        return cls(
            trading_mode=_env("TRADING_MODE", "DEMO").upper(),
            execution_mode=_env("LIVE_EXECUTION_MODE", "READ_ONLY").upper(),
            environment=_env("LIVE_ENVIRONMENT", "LIVE").upper(),
            strategy_id=_env("LIVE_STRATEGY_ID", "btc-updown-5m"),
            strategy_version=_env("LIVE_STRATEGY_VERSION", "strategy-v1"),
            provenance_source=_env("LIVE_PROVENANCE_SOURCE", "TRADER").upper(),
            paper_trading_enabled=_bool_env("LIVE_PAPER_TRADING_ENABLED", False),
            market_ws_enabled=_bool_env("POLYMARKET_MARKET_WS_ENABLED", False),
            market_discovery_interval_seconds=int(_env("LIVE_MARKET_DISCOVERY_INTERVAL_SECONDS", "5") or "5"),
            paper_taker_fee_rate=_decimal_env("LIVE_PAPER_TAKER_FEE_RATE", "0.07"),
            raw_market_ws_payloads_enabled=_bool_env("LIVE_RAW_MARKET_WS_PAYLOADS_ENABLED", False),
            snapshot_min_interval_seconds=_decimal_env("LIVE_SNAPSHOT_MIN_INTERVAL_SECONDS", "0.5"),
            market_ws_ingress_queue_capacity=int(
                _env("LIVE_MARKET_WS_INGRESS_QUEUE_CAPACITY", "32") or "32"
            ),
            snapshot_retention_days=int(_env("LIVE_SNAPSHOT_RETENTION_DAYS", "30") or "30"),
            archive_retention_days=int(_env("LIVE_ARCHIVE_RETENTION_DAYS", "365") or "365"),
            archive_bucket=_env("LIVE_ARCHIVE_GCS_BUCKET", ""),
            archive_prefix=_env("LIVE_ARCHIVE_GCS_PREFIX", "polymarket-live/snapshots"),
            live_module_enabled=_bool_env("LIVE_MODULE_ENABLED", False),
            live_trading_enabled=_bool_env("LIVE_TRADING_ENABLED", False),
            live_order_submission_enabled=_bool_env("LIVE_ORDER_SUBMISSION_ENABLED", False),
            live_adapter=_env("LIVE_ADAPTER", "mock").lower(),
            live_kill_switch_default=_bool_env("LIVE_KILL_SWITCH", True),
            pause_entries_default=_bool_env("LIVE_PAUSE_ENTRIES", True),
            canary_armed=_bool_env("LIVE_CANARY_ARMED", False),
            continuous_trading_enabled=_bool_env("LIVE_CONTINUOUS_TRADING_ENABLED", False),
            hold_to_resolution=_bool_env("LIVE_HOLD_TO_RESOLUTION", True),
            split_exit_enabled=_bool_env("LIVE_SPLIT_EXIT_ENABLED", False),
            split_managed_shares=_decimal_env("LIVE_SPLIT_MANAGED_SHARES", "5"),
            canary_event_limit=int(_env("LIVE_CANARY_EVENT_LIMIT", "1") or "1"),
            default_trade_amount_usd=_decimal_env("LIVE_DEFAULT_TRADE_AMOUNT_USD", "8"),
            max_trade_amount_usd=_decimal_env("LIVE_MAX_TRADE_AMOUNT_USD", "8"),
            max_total_exposure_usd=_decimal_env("LIVE_MAX_TOTAL_EXPOSURE_USD", "8"),
            max_open_deals=int(_env("LIVE_MAX_OPEN_DEALS", "1") or "1"),
            max_trade_tokens=_decimal_env("LIVE_MAX_TRADE_TOKENS", "8"),
            max_open_orders=int(_env("LIVE_MAX_OPEN_ORDERS", "2") or "2"),
            max_active_rules=int(_env("LIVE_MAX_ACTIVE_RULES", "1") or "1"),
            max_daily_realized_loss_usd=_decimal_env("LIVE_MAX_DAILY_REALIZED_LOSS_USD", "10"),
            max_consecutive_failed_orders=int(_env("LIVE_MAX_CONSECUTIVE_FAILED_ORDERS", "3") or "3"),
            max_consecutive_losing_deals=int(_env("LIVE_MAX_CONSECUTIVE_LOSING_DEALS", "5") or "5"),
            entry_order_type=_env("LIVE_ENTRY_ORDER_TYPE", "FAK").upper(),
            partial_fills_allowed=_bool_env("LIVE_PARTIAL_FILLS_ALLOWED", True),
            strategy_entry_price=_decimal_env("LIVE_STRATEGY_ENTRY_PRICE", "0.74"),
            strategy_entry_max_price=_decimal_env("LIVE_STRATEGY_ENTRY_MAX_PRICE", "0.76"),
            strategy_take_profit_price=_decimal_env("LIVE_STRATEGY_TAKE_PROFIT_PRICE", "0.96"),
            strategy_stop_price=_decimal_env("LIVE_STRATEGY_STOP_PRICE", "0.66"),
            strategy_emergency_price=_decimal_env("LIVE_STRATEGY_EMERGENCY_PRICE", "0.60"),
            strategy_stop_min_price=_decimal_env("LIVE_STRATEGY_STOP_MIN_PRICE", "0.01"),
            strategy_emergency_min_price=_decimal_env("LIVE_STRATEGY_EMERGENCY_MIN_PRICE", "0.01"),
            strategy_entry_window_seconds=int(_env("LIVE_STRATEGY_ENTRY_WINDOW_SECONDS", "120") or "120"),
            strategy_entry_cutoff_seconds_before_close=int(
                _env("LIVE_STRATEGY_ENTRY_CUTOFF_SECONDS_BEFORE_CLOSE", "60") or "60"
            ),
            stop_loss_order_type=_env("LIVE_STOP_LOSS_ORDER_TYPE", "FAK").upper(),
            max_exit_slippage=_decimal_env("LIVE_MAX_EXIT_SLIPPAGE", "0.05"),
            stop_loss_retry_delay_ms=int(_env("LIVE_STOP_LOSS_RETRY_DELAY_MS", "500") or "500"),
            stop_optimistic_submit_enabled=_bool_env(
                "LIVE_STOP_OPTIMISTIC_SUBMIT_ENABLED", True
            ),
            stop_capitulation_enabled=_bool_env(
                "LIVE_STOP_CAPITULATION_ENABLED", True
            ),
            stop_capitulation_seconds_before_close=int(
                _env("LIVE_STOP_CAPITULATION_SECONDS_BEFORE_CLOSE", "45") or "45"
            ),
            exit_supervisor_sla_seconds=float(
                _env("LIVE_EXIT_SUPERVISOR_SLA_SECONDS", "2") or "2"
            ),
            waiting_sellable_sla_seconds=float(
                _env("LIVE_WAITING_SELLABLE_SLA_SECONDS", "2") or "2"
            ),
            entry_signal_max_age_ms=int(
                _env("LIVE_ENTRY_SIGNAL_MAX_AGE_MS", "1500") or "1500"
            ),
            entry_order_submit_deadline_ms=int(
                _env("LIVE_ENTRY_ORDER_SUBMIT_DEADLINE_MS", "2500") or "2500"
            ),
            entry_fill_max_adverse_deviation=_decimal_env(
                "LIVE_ENTRY_FILL_MAX_ADVERSE_DEVIATION", "0.03"
            ),
            exit_supervisor_max_concurrent_book_fetches=int(
                _env("LIVE_EXIT_SUPERVISOR_MAX_CONCURRENT_BOOK_FETCHES", "4") or "4"
            ),
            exit_supervisor_tick_budget_seconds=float(
                _env("LIVE_EXIT_SUPERVISOR_TICK_BUDGET_SECONDS", "3") or "3"
            ),
            exit_supervisor_first_eval_sla_seconds=float(
                _env("LIVE_EXIT_SUPERVISOR_FIRST_EVAL_SLA_SECONDS", "2") or "2"
            ),
            exit_supervisor_stop_to_submit_sla_seconds=float(
                _env("LIVE_EXIT_SUPERVISOR_STOP_TO_SUBMIT_SLA_SECONDS", "2") or "2"
            ),
            critical_frame_coalesce_enabled=_bool_env(
                "LIVE_CRITICAL_FRAME_COALESCE_ENABLED", True
            ),
            critical_frame_max_depth=int(
                _env("LIVE_CRITICAL_FRAME_MAX_DEPTH", "24") or "24"
            ),
            stop_forensic_capture_enabled=_bool_env(
                "LIVE_STOP_FORENSIC_CAPTURE_ENABLED", True
            ),
            stop_forensic_db_path=_env("LIVE_STOP_FORENSIC_DB_PATH", ""),
            stop_forensic_queue_capacity=int(
                _env("LIVE_STOP_FORENSIC_QUEUE_CAPACITY", "512") or "512"
            ),
            stop_forensic_batch_size=int(
                _env("LIVE_STOP_FORENSIC_BATCH_SIZE", "64") or "64"
            ),
            stop_forensic_max_ladder_levels=int(
                _env("LIVE_STOP_FORENSIC_MAX_LADDER_LEVELS", "32") or "32"
            ),
            stop_forensic_ladder_buffer_multiple=_decimal_env(
                "LIVE_STOP_FORENSIC_LADDER_BUFFER_MULTIPLE", "1.25"
            ),
            exit_forensic_deep_capture_max_vwap=_decimal_env(
                "LIVE_EXIT_FORENSIC_DEEP_CAPTURE_MAX_VWAP", "0.55"
            ),
            exit_forensic_acceptable_min_vwap=_decimal_env(
                "LIVE_EXIT_FORENSIC_ACCEPTABLE_MIN_VWAP", "0.60"
            ),
            entry_liquidity_capture_enabled=_bool_env(
                "LIVE_ENTRY_LIQUIDITY_CAPTURE_ENABLED", True
            ),
            position_excursion_enabled=_bool_env(
                "LIVE_POSITION_EXCURSION_ENABLED", True
            ),
            entry_liquidity_bucket_levels=_decimal_tuple_env(
                "LIVE_ENTRY_LIQUIDITY_BUCKET_LEVELS", "0.66,0.60,0.55,0.46"
            ),
            entry_liquidity_buffer_multiples=_decimal_tuple_env(
                "LIVE_ENTRY_LIQUIDITY_BUFFER_MULTIPLES", "3,4,5"
            ),
            entry_liquidity_deep_capture_max_vwap=_decimal_env(
                "LIVE_ENTRY_LIQUIDITY_DEEP_CAPTURE_MAX_VWAP", "0.60"
            ),
            btc_feed_provider=_env("LIVE_BTC_FEED_PROVIDER", "polybolt").lower(),
            btc_feed_stall_seconds=float(
                _env("LIVE_BTC_FEED_STALL_SECONDS", "10") or "10"
            ),
            btc_open_tick_max_offset_ms=int(
                _env("LIVE_BTC_OPEN_TICK_MAX_OFFSET_MS", "2000") or "2000"
            ),
            btc_gate_mode=_env("LIVE_BTC_GATE_MODE", "observe").lower(),
            btc_gate_min_delta_usd=_decimal_env("LIVE_BTC_GATE_MIN_DELTA_USD", "10"),
            btc_gate_max_delta_usd=_optional_decimal_env("LIVE_BTC_GATE_MAX_DELTA_USD"),
            btc_max_price_age_ms=int(
                _env("LIVE_BTC_MAX_PRICE_AGE_MS", "5000") or "5000"
            ),
            require_clean_runtime=_bool_env("LIVE_REQUIRE_CLEAN_RUNTIME", True),
            approved_git_sha=_env("LIVE_APPROVED_GIT_SHA", "").strip(),
            approved_runtime_hash=_env("LIVE_APPROVED_RUNTIME_HASH", "").strip(),
            redemption_mode=_env("LIVE_REDEMPTION_MODE", "manual").lower(),
            adapter_scenario=_env("LIVE_MOCK_SCENARIO", "filled").lower(),
            operator_token=_env("LIVE_OPERATOR_TOKEN", ""),
            login_username=_env("LIVE_LOGIN_USERNAME", "Admin@system.com"),
            login_password_hash=_env("LIVE_LOGIN_PASSWORD_HASH", ""),
            session_secret=_env("LIVE_SESSION_SECRET", ""),
            session_ttl_seconds=int(_env("LIVE_SESSION_TTL_SECONDS", "0") or "0"),
            login_rate_limit_per_minute=int(_env("LIVE_LOGIN_RATE_LIMIT_PER_MINUTE", "5") or "5"),
            public_base_url=_env("LIVE_PUBLIC_BASE_URL", "https://live-poly.dvirtechnologies.com"),
            live_db_path=_env("LIVE_DB_PATH", "/opt/polymarket-btc-live/poly_live.sqlite3"),
            trader_socket_path=_env("LIVE_TRADER_SOCKET_PATH", "/run/polymarket/trader.sock"),
            backup_dir=_env("LIVE_BACKUP_DIR", "/opt/polymarket-btc-live/backups"),
            backup_retention_days=int(_env("LIVE_BACKUP_RETENTION_DAYS", "7") or "7"),
            backup_max_total_bytes=int(_env("LIVE_BACKUP_MAX_TOTAL_BYTES", "1073741824") or "1073741824"),
            backup_warning_threshold_percent=int(_env("LIVE_BACKUP_WARNING_THRESHOLD_PERCENT", "80") or "80"),
            clob_host=_env("POLYMARKET_CLOB_HOST", "https://clob.polymarket.com"),
            data_api_host=_env("POLYMARKET_DATA_API_HOST", "https://data-api.polymarket.com"),
            market_ws_url=_env("POLYMARKET_MARKET_WS_URL", "wss://ws-subscriptions-clob.polymarket.com/ws/market"),
            user_ws_url=_env("POLYMARKET_USER_WS_URL", "wss://ws-subscriptions-clob.polymarket.com/ws/user"),
            user_ws_enabled=_bool_env("POLYMARKET_USER_WS_ENABLED", True),
            max_market_data_age_seconds=int(_env("LIVE_MARKET_DATA_STALE_AFTER_SECONDS", _env("LIVE_MAX_MARKET_DATA_AGE_SECONDS", "1")) or "1"),
            max_user_state_age_seconds=int(_env("LIVE_USER_STATE_STALE_AFTER_SECONDS", "15") or "15"),
            max_reconciliation_age_seconds=int(_env("LIVE_RECONCILIATION_MAX_AGE_SECONDS", _env("LIVE_MAX_RECONCILIATION_AGE_SECONDS", "30")) or "30"),
            reconciliation_interval_seconds=int(_env("LIVE_RECONCILIATION_INTERVAL_SECONDS", "15") or "15"),
            reconciliation_active_interval_seconds=int(_env("LIVE_RECONCILIATION_ACTIVE_INTERVAL_SECONDS", "3") or "3"),
            trade_fetch_incremental_enabled=_bool_env("LIVE_TRADE_FETCH_INCREMENTAL_ENABLED", True),
            trade_fetch_overlap_seconds=float(_env("LIVE_TRADE_FETCH_OVERLAP_SECONDS", "300") or "300"),
            trade_fetch_max_pages=int(_env("LIVE_TRADE_FETCH_MAX_PAGES", "25") or "25"),
            trade_fetch_max_trades=int(_env("LIVE_TRADE_FETCH_MAX_TRADES", "2500") or "2500"),
            trade_fetch_time_budget_seconds=float(_env("LIVE_TRADE_FETCH_TIME_BUDGET_SECONDS", "10") or "10"),
            trade_fetch_min_slice_seconds=float(_env("LIVE_TRADE_FETCH_MIN_SLICE_SECONDS", "60") or "60"),
            trade_fill_drift_lookback_hours=float(_env("LIVE_TRADE_FILL_DRIFT_LOOKBACK_HOURS", "24") or "24"),
            order_heartbeat_interval_seconds=int(_env("LIVE_ORDER_HEARTBEAT_INTERVAL_SECONDS", "5") or "5"),
            recovery_stability_seconds=float(_env("LIVE_RECOVERY_STABILITY_SECONDS", "4") or "4"),
            recovery_detection_debounce_seconds=float(
                _env("LIVE_RECOVERY_DETECTION_DEBOUNCE_SECONDS", "2") or "2"
            ),
            geographic_preflight_ttl_seconds=int(_env("LIVE_GEOGRAPHIC_PREFLIGHT_TTL_SECONDS", "3600") or "3600"),
            profile_address=_env("POLYMARKET_PROFILE_ADDRESS", ""),
            account_login_type=_env("POLYMARKET_ACCOUNT_LOGIN_TYPE", "email").lower(),
            signer_address=_env("POLYMARKET_SIGNER_ADDRESS", _env("POLY_ADDRESS", "")),
            funder_address=_env("POLYMARKET_FUNDER_ADDRESS", ""),
            signature_type=int(_env("POLYMARKET_SIGNATURE_TYPE", "1") or "1"),
            google_project_id=_env("GOOGLE_CLOUD_PROJECT", ""),
            google_secret_prefix=_env("GOOGLE_SECRET_MANAGER_PREFIX", ""),
            google_private_key_secret_version=_env(
                "POLYMARKET_PRIVATE_KEY_SECRET_VERSION", "1"
            ),
            private_signing_readiness_enabled=_bool_env(
                "LIVE_PRIVATE_SIGNING_READINESS_ENABLED", False
            ),
        )

    def validation_errors(self) -> list[str]:
        errors: list[str] = []
        if self.trading_mode not in {"DEMO", "LIVE"}:
            errors.append("TRADING_MODE must be DEMO or LIVE")
        if self.execution_mode not in {"READ_ONLY", "PAPER_TRADING", "REAL_TRADING"}:
            errors.append("LIVE_EXECUTION_MODE must be READ_ONLY, PAPER_TRADING or REAL_TRADING")
        if self.environment not in {"LIVE", "STAGING", "TEST", "DEMO"}:
            errors.append("LIVE_ENVIRONMENT must be LIVE, STAGING, TEST or DEMO")
        if not self.strategy_id or not self.strategy_version or not self.provenance_source:
            errors.append("dashboard provenance identifiers must be configured")
        if self.paper_trading_enabled and self.execution_mode != "PAPER_TRADING":
            errors.append("LIVE_PAPER_TRADING_ENABLED requires LIVE_EXECUTION_MODE=PAPER_TRADING")
        if self.paper_trading_enabled and (
            self.live_trading_enabled or self.live_order_submission_enabled
        ):
            errors.append("PAPER_TRADING cannot be combined with real trading or order submission")
        if self.paper_taker_fee_rate < 0 or self.paper_taker_fee_rate > Decimal("1"):
            errors.append("LIVE_PAPER_TAKER_FEE_RATE must be between 0 and 1")
        if self.raw_market_ws_payloads_enabled and self.trading_mode == "LIVE":
            errors.append("raw Market WebSocket payload persistence must remain disabled in LIVE")
        if self.snapshot_min_interval_seconds < Decimal("0.5"):
            errors.append("LIVE_SNAPSHOT_MIN_INTERVAL_SECONDS must be >= 0.5")
        if self.market_ws_ingress_queue_capacity < 2:
            errors.append("LIVE_MARKET_WS_INGRESS_QUEUE_CAPACITY must be >= 2")
        if self.snapshot_retention_days != 30:
            errors.append("LIVE_SNAPSHOT_RETENTION_DAYS must remain 30")
        if self.archive_retention_days != 365:
            errors.append("LIVE_ARCHIVE_RETENTION_DAYS must remain 365")
        if self.live_adapter not in {"mock", "polymarket"}:
            errors.append("LIVE_ADAPTER must be mock or polymarket")
        if self.entry_order_type != "FAK":
            errors.append("LIVE_ENTRY_ORDER_TYPE must remain FAK")
        if not self.partial_fills_allowed:
            errors.append("LIVE_PARTIAL_FILLS_ALLOWED must remain true for FAK lifecycle")
        if self.stop_loss_order_type != "FAK":
            errors.append("LIVE_STOP_LOSS_ORDER_TYPE must remain FAK for the latched 0.66 exit")
        if self.redemption_mode not in {"manual", "approval", "automatic"}:
            errors.append("LIVE_REDEMPTION_MODE must be manual, approval, or automatic")
        if self.default_trade_amount_usd <= 0:
            errors.append("LIVE_DEFAULT_TRADE_AMOUNT_USD must be positive")
        if self.max_trade_amount_usd <= 0:
            errors.append("LIVE_MAX_TRADE_AMOUNT_USD must be positive")
        if self.default_trade_amount_usd > self.max_trade_amount_usd:
            errors.append("default trade amount exceeds max trade amount")
        if self.default_trade_amount_usd != Decimal("8") or self.max_trade_amount_usd != Decimal("8"):
            errors.append("entry amount and cap must remain exactly $8 All-In")
        if self.max_total_exposure_usd != Decimal("8"):
            errors.append("LIVE_MAX_TOTAL_EXPOSURE_USD must remain exactly 8")
        if self.max_trade_tokens != Decimal("8"):
            errors.append("LIVE_MAX_TRADE_TOKENS must remain exactly 8")
        if self.split_managed_shares != Decimal("5"):
            errors.append("LIVE_SPLIT_MANAGED_SHARES must remain exactly 5")
        if self.max_open_deals != 1:
            errors.append("LIVE_MAX_OPEN_DEALS must remain exactly 1")
        if self.max_active_rules != 1:
            errors.append("LIVE_MAX_ACTIVE_RULES must remain exactly 1")
        if self.max_daily_realized_loss_usd != Decimal("10"):
            errors.append("LIVE_MAX_DAILY_REALIZED_LOSS_USD must remain exactly 10")
        if self.google_project_id and self.google_private_key_secret_version != "1":
            errors.append("POLYMARKET_PRIVATE_KEY_SECRET_VERSION must remain pinned to 1")
        expected_strategy = (
            (self.strategy_entry_price, Decimal("0.74")),
            (self.strategy_entry_max_price, Decimal("0.76")),
            (self.strategy_take_profit_price, Decimal("0.96")),
            (self.strategy_stop_price, Decimal("0.66")),
            (self.strategy_emergency_price, Decimal("0.60")),
            (self.strategy_stop_min_price, Decimal("0.01")),
            (self.strategy_emergency_min_price, Decimal("0.01")),
        )
        if any(actual != expected for actual, expected in expected_strategy):
            errors.append("strategy prices are immutable for this LIVE build")
        if self.strategy_entry_window_seconds != 120:
            errors.append("entry window must remain exactly 120 seconds")
        if self.strategy_entry_cutoff_seconds_before_close != 60:
            errors.append("entry cutoff must remain exactly 60 seconds before close")
        if self.order_heartbeat_interval_seconds != 5:
            errors.append("order heartbeat interval must remain exactly 5 seconds")
        if not 0 < self.recovery_stability_seconds <= 5:
            errors.append("LIVE_RECOVERY_STABILITY_SECONDS must be > 0 and <= 5")
        if not 0 <= self.recovery_detection_debounce_seconds <= 5:
            errors.append(
                "LIVE_RECOVERY_DETECTION_DEBOUNCE_SECONDS must be >= 0 and <= 5"
            )
        if self.geographic_preflight_ttl_seconds < 60:
            errors.append("LIVE_GEOGRAPHIC_PREFLIGHT_TTL_SECONDS must be >= 60")
        if self.canary_event_limit != 1:
            errors.append("LIVE_CANARY_EVENT_LIMIT must remain exactly 1")
        if self.max_exit_slippage > Decimal("0.05"):
            errors.append("LIVE_MAX_EXIT_SLIPPAGE must be <= 0.05")
        if self.stop_loss_retry_delay_ms < 0:
            errors.append(
                "LIVE_STOP_LOSS_RETRY_DELAY_MS must be >= 0"
            )
        if not 0 <= self.stop_capitulation_seconds_before_close <= 300:
            errors.append(
                "LIVE_STOP_CAPITULATION_SECONDS_BEFORE_CLOSE must be "
                "between 0 and 300"
            )
        if not 0.25 <= self.exit_supervisor_sla_seconds <= 30:
            errors.append(
                "LIVE_EXIT_SUPERVISOR_SLA_SECONDS must be between 0.25 and 30"
            )
        if not 0.25 <= self.waiting_sellable_sla_seconds <= 30:
            errors.append(
                "LIVE_WAITING_SELLABLE_SLA_SECONDS must be between 0.25 and 30"
            )
        if not 250 <= self.entry_signal_max_age_ms <= 10000:
            errors.append(
                "LIVE_ENTRY_SIGNAL_MAX_AGE_MS must be between 250 and 10000"
            )
        if not 500 <= self.entry_order_submit_deadline_ms <= 10000:
            errors.append(
                "LIVE_ENTRY_ORDER_SUBMIT_DEADLINE_MS must be between 500 and 10000"
            )
        if not Decimal("0") < self.entry_fill_max_adverse_deviation <= Decimal("0.10"):
            errors.append(
                "LIVE_ENTRY_FILL_MAX_ADVERSE_DEVIATION must be > 0 and <= 0.10"
            )
        if not 1 <= self.exit_supervisor_max_concurrent_book_fetches <= 16:
            errors.append(
                "LIVE_EXIT_SUPERVISOR_MAX_CONCURRENT_BOOK_FETCHES must be between 1 and 16"
            )
        if not 0.5 <= self.exit_supervisor_tick_budget_seconds <= 30:
            errors.append(
                "LIVE_EXIT_SUPERVISOR_TICK_BUDGET_SECONDS must be between 0.5 and 30"
            )
        if not 0.25 <= self.exit_supervisor_first_eval_sla_seconds <= 30:
            errors.append(
                "LIVE_EXIT_SUPERVISOR_FIRST_EVAL_SLA_SECONDS must be between 0.25 and 30"
            )
        if not 0.25 <= self.exit_supervisor_stop_to_submit_sla_seconds <= 30:
            errors.append(
                "LIVE_EXIT_SUPERVISOR_STOP_TO_SUBMIT_SLA_SECONDS must be between 0.25 and 30"
            )
        bucket_levels = list(self.entry_liquidity_bucket_levels)
        if not (
            1 <= len(bucket_levels) <= 8
            and all(Decimal("0") < lvl < Decimal("1") for lvl in bucket_levels)
            and all(
                a > b for a, b in zip(bucket_levels, bucket_levels[1:])
            )
        ):
            errors.append(
                "LIVE_ENTRY_LIQUIDITY_BUCKET_LEVELS must be 1-8 strictly "
                "descending values in (0, 1)"
            )
        multiples = list(self.entry_liquidity_buffer_multiples)
        if not (
            1 <= len(multiples) <= 6
            and all(m > Decimal("1") for m in multiples)
            and all(a < b for a, b in zip(multiples, multiples[1:]))
        ):
            errors.append(
                "LIVE_ENTRY_LIQUIDITY_BUFFER_MULTIPLES must be 1-6 ascending "
                "values greater than 1"
            )
        if not (
            Decimal("0") < self.entry_liquidity_deep_capture_max_vwap
            <= Decimal("1")
        ):
            errors.append(
                "LIVE_ENTRY_LIQUIDITY_DEEP_CAPTURE_MAX_VWAP must be > 0 and <= 1"
            )
        if not 4 <= self.critical_frame_max_depth <= 1024:
            errors.append(
                "LIVE_CRITICAL_FRAME_MAX_DEPTH must be between 4 and 1024"
            )
        if not 8 <= self.stop_forensic_queue_capacity <= 65536:
            errors.append(
                "LIVE_STOP_FORENSIC_QUEUE_CAPACITY must be between 8 and 65536"
            )
        if not 1 <= self.stop_forensic_batch_size <= 1024:
            errors.append(
                "LIVE_STOP_FORENSIC_BATCH_SIZE must be between 1 and 1024"
            )
        if not 1 <= self.stop_forensic_max_ladder_levels <= 256:
            errors.append(
                "LIVE_STOP_FORENSIC_MAX_LADDER_LEVELS must be between 1 and 256"
            )
        if not (
            Decimal("1") <= self.stop_forensic_ladder_buffer_multiple <= Decimal("10")
        ):
            errors.append(
                "LIVE_STOP_FORENSIC_LADDER_BUFFER_MULTIPLE must be between 1 and 10"
            )
        if self.btc_feed_provider not in {"rtds", "polybolt", "candlestick"}:
            errors.append("LIVE_BTC_FEED_PROVIDER must be rtds, polybolt or candlestick")
        if not 2 <= self.btc_feed_stall_seconds <= 120:
            errors.append("LIVE_BTC_FEED_STALL_SECONDS must be between 2 and 120")
        if not 0 <= self.btc_open_tick_max_offset_ms <= 10000:
            errors.append(
                "LIVE_BTC_OPEN_TICK_MAX_OFFSET_MS must be between 0 and 10000"
            )
        if self.btc_gate_mode not in {"off", "observe", "enforce"}:
            errors.append("LIVE_BTC_GATE_MODE must be off, observe or enforce")
        if not self.btc_gate_min_delta_usd.is_finite() or self.btc_gate_min_delta_usd < 0:
            errors.append("LIVE_BTC_GATE_MIN_DELTA_USD must be >= 0")
        if self.btc_gate_max_delta_usd is not None and (
            not self.btc_gate_max_delta_usd.is_finite()
            or self.btc_gate_max_delta_usd <= self.btc_gate_min_delta_usd
        ):
            errors.append(
                "LIVE_BTC_GATE_MAX_DELTA_USD must be greater than "
                "LIVE_BTC_GATE_MIN_DELTA_USD"
            )
        if not 1000 <= self.btc_max_price_age_ms <= 30000:
            errors.append("LIVE_BTC_MAX_PRICE_AGE_MS must be between 1000 and 30000")
        return errors

    def paper_trading_active(self) -> bool:
        return (
            self.live_module_enabled
            and self.execution_mode == "PAPER_TRADING"
            and self.paper_trading_enabled
            and not self.live_trading_enabled
            and not self.live_order_submission_enabled
        )

    def real_submission_armed(self) -> bool:
        return (
            self.trading_mode == "LIVE"
            and self.execution_mode == "REAL_TRADING"
            and self.live_module_enabled
            and self.live_trading_enabled
            and self.live_order_submission_enabled
            and self.live_adapter == "polymarket"
            and (self.canary_armed or self.continuous_trading_enabled)
            and not self.pause_entries_default
            and not self.live_kill_switch_default
        )

    def safe_public_dict(self) -> dict[str, object]:
        return {
            "trading_mode": self.trading_mode,
            "execution_mode": self.execution_mode,
            "environment": self.environment,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "provenance_source": self.provenance_source,
            "paper_trading_enabled": self.paper_trading_enabled,
            "paper_trading_active": self.paper_trading_active(),
            "market_ws_enabled": self.market_ws_enabled,
            "paper_taker_fee_rate": str(self.paper_taker_fee_rate),
            "raw_market_ws_payloads_enabled": self.raw_market_ws_payloads_enabled,
            "snapshot_min_interval_seconds": str(self.snapshot_min_interval_seconds),
            "snapshot_retention_days": self.snapshot_retention_days,
            "archive_retention_days": self.archive_retention_days,
            "archive_configured": bool(self.archive_bucket),
            "live_module_enabled": self.live_module_enabled,
            "live_trading_enabled": self.live_trading_enabled,
            "live_order_submission_enabled": self.live_order_submission_enabled,
            "live_adapter": self.live_adapter,
            "live_kill_switch_default": self.live_kill_switch_default,
            "pause_entries_default": self.pause_entries_default,
            "canary_armed": self.canary_armed,
            "continuous_trading_enabled": self.continuous_trading_enabled,
            "hold_to_resolution": self.hold_to_resolution,
            "split_exit_enabled": self.split_exit_enabled,
            "split_managed_shares": str(self.split_managed_shares),
            "canary_event_limit": self.canary_event_limit,
            "default_trade_amount_usd": str(self.default_trade_amount_usd),
            "max_trade_amount_usd": str(self.max_trade_amount_usd),
            "max_total_exposure_usd": str(self.max_total_exposure_usd),
            "max_open_deals": self.max_open_deals,
            "max_open_orders": self.max_open_orders,
            "max_trade_tokens": str(self.max_trade_tokens),
            "max_active_rules": self.max_active_rules,
            "max_daily_realized_loss_usd": str(self.max_daily_realized_loss_usd),
            "max_consecutive_failed_orders": self.max_consecutive_failed_orders,
            "max_consecutive_losing_deals": self.max_consecutive_losing_deals,
            "entry_order_type": self.entry_order_type,
            "partial_fills_allowed": self.partial_fills_allowed,
            "strategy_entry_price": str(self.strategy_entry_price),
            "strategy_entry_max_price": str(self.strategy_entry_max_price),
            "strategy_take_profit_price": str(self.strategy_take_profit_price),
            "strategy_stop_price": str(self.strategy_stop_price),
            "strategy_emergency_price": str(self.strategy_emergency_price),
            "stop_loss_order_type": self.stop_loss_order_type,
            "max_exit_slippage": str(self.max_exit_slippage),
            "stop_loss_retry_delay_ms": self.stop_loss_retry_delay_ms,
            "stop_optimistic_submit_enabled": self.stop_optimistic_submit_enabled,
            "stop_capitulation_enabled": self.stop_capitulation_enabled,
            "stop_capitulation_seconds_before_close": (
                self.stop_capitulation_seconds_before_close
            ),
            "exit_supervisor_sla_seconds": self.exit_supervisor_sla_seconds,
            "waiting_sellable_sla_seconds": self.waiting_sellable_sla_seconds,
            "entry_signal_max_age_ms": self.entry_signal_max_age_ms,
            "entry_order_submit_deadline_ms": self.entry_order_submit_deadline_ms,
            "entry_fill_max_adverse_deviation": str(
                self.entry_fill_max_adverse_deviation
            ),
            "exit_supervisor_max_concurrent_book_fetches": (
                self.exit_supervisor_max_concurrent_book_fetches
            ),
            "exit_supervisor_tick_budget_seconds": (
                self.exit_supervisor_tick_budget_seconds
            ),
            "exit_supervisor_first_eval_sla_seconds": (
                self.exit_supervisor_first_eval_sla_seconds
            ),
            "exit_supervisor_stop_to_submit_sla_seconds": (
                self.exit_supervisor_stop_to_submit_sla_seconds
            ),
            "critical_frame_coalesce_enabled": (
                self.critical_frame_coalesce_enabled
            ),
            "critical_frame_max_depth": self.critical_frame_max_depth,
            "stop_forensic_capture_enabled": self.stop_forensic_capture_enabled,
            "stop_forensic_queue_capacity": self.stop_forensic_queue_capacity,
            "stop_forensic_batch_size": self.stop_forensic_batch_size,
            "stop_forensic_max_ladder_levels": self.stop_forensic_max_ladder_levels,
            "stop_forensic_ladder_buffer_multiple": str(
                self.stop_forensic_ladder_buffer_multiple
            ),
            "exit_forensic_deep_capture_max_vwap": str(
                self.exit_forensic_deep_capture_max_vwap
            ),
            "exit_forensic_acceptable_min_vwap": str(
                self.exit_forensic_acceptable_min_vwap
            ),
            "entry_liquidity_capture_enabled": (
                self.entry_liquidity_capture_enabled
            ),
            "position_excursion_enabled": self.position_excursion_enabled,
            "entry_liquidity_bucket_levels": ",".join(
                str(lvl) for lvl in self.entry_liquidity_bucket_levels
            ),
            "entry_liquidity_buffer_multiples": ",".join(
                str(m) for m in self.entry_liquidity_buffer_multiples
            ),
            "entry_liquidity_deep_capture_max_vwap": str(
                self.entry_liquidity_deep_capture_max_vwap
            ),
            "btc_feed_provider": self.btc_feed_provider,
            "btc_feed_stall_seconds": self.btc_feed_stall_seconds,
            "btc_open_tick_max_offset_ms": self.btc_open_tick_max_offset_ms,
            "btc_gate_mode": self.btc_gate_mode,
            "btc_gate_min_delta_usd": str(self.btc_gate_min_delta_usd),
            "btc_gate_max_delta_usd": (
                str(self.btc_gate_max_delta_usd)
                if self.btc_gate_max_delta_usd is not None else None
            ),
            "btc_max_price_age_ms": self.btc_max_price_age_ms,
            "require_clean_runtime": self.require_clean_runtime,
            "approved_git_sha_configured": bool(self.approved_git_sha),
            "approved_runtime_hash_configured": bool(self.approved_runtime_hash),
            "redemption_mode": self.redemption_mode,
            "operator_auth_configured": bool(self.operator_token),
            "login_configured": bool(self.login_password_hash and self.session_secret),
            "login_username": self.login_username,
            "session_persistent_until_logout": self.session_ttl_seconds <= 0,
            "public_base_url": self.public_base_url,
            "live_db_path_configured": bool(self.live_db_path),
            "trader_socket_configured": bool(self.trader_socket_path),
            "backup_dir_configured": bool(self.backup_dir),
            "profile_address_configured": bool(self.profile_address),
            "account_login_type": self.account_login_type,
            "signer_address_configured": bool(self.signer_address),
            "funder_address_configured": bool(self.funder_address),
            "signature_type": self.signature_type,
            "private_key_secret_version": self.google_private_key_secret_version,
            "private_signing_readiness_enabled": self.private_signing_readiness_enabled,
            "real_submission_armed": self.real_submission_armed(),
        }


def redact(value: object) -> str:
    text = "" if value is None else str(value)
    if not text:
        return ""
    return "[CONFIGURED]"


def redact_mapping(mapping: dict[str, object], secret_markers: Iterable[str] = SECRET_MARKERS) -> dict[str, object]:
    redacted: dict[str, object] = {}
    markers = tuple(marker.upper() for marker in secret_markers)
    for key, value in mapping.items():
        redacted[key] = redact(value) if any(marker in key.upper() for marker in markers) else value
    return redacted
