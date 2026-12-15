from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time as monotonic_time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .repository import LiveRepository, row_to_dict

DISPLAY_TIMEZONE = "Asia/Jerusalem"
# "all" range: everything from before the first live trade up to the end of today.
ALL_TIME_START_DAY = date(2020, 1, 1)
VERIFIED = {"VERIFIED", "RECONCILED", "DERIVED_VERIFIED"}
# Deal count is small (grouped by condition_id, not raw fills) — a generous cap
# lets the dashboard pull the whole date window in one call and filter/paginate
# client-side, while still bounding one query's result size.
EXTERNAL_DEALS_MAX_PAGE_SIZE = 5000
ACTIVE_INTENT_STATES = {
    "RESERVED", "SUBMITTING", "SUBMITTED", "LIVE", "PARTIAL",
    "RECONCILIATION_REQUIRED", "CANCEL_REQUESTED", "CANCEL_UNCERTAIN",
}
ACTIVE_POSITION_STATES = {
    "OPEN", "TP_OPEN", "EXITING", "EXIT_PENDING", "PARTIALLY_EXITED",
    "EXIT_RECONCILIATION_REQUIRED", "DUST", "REDEEM_PENDING",
}
_EVENT_RE = re.compile(r"btc-updown-5m-(\d{10})")


class DashboardQueryError(RuntimeError):
    pass


@dataclass(frozen=True)
class DateWindow:
    start_utc: datetime
    end_utc: datetime
    key: str

    def sql(self) -> tuple[str, str]:
        return (self.start_utc.isoformat(), self.end_utc.isoformat())


def decimal_value(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def number_value(value: Decimal | float | int | None) -> float | None:
    if value is None:
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def metric(
    value: Any,
    *,
    quality: str,
    unit: str | None,
    as_of: str | None,
    source: str,
    verified: bool,
    stale: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "value": value,
        "quality": quality,
        "unit": unit,
        "as_of": as_of,
        "source": source,
        "verified": verified,
        "stale": stale,
        "reason": reason,
    }


def masked(value: Any, *, visible: int = 6) -> str | None:
    raw = str(value or "")
    if not raw:
        return None
    if len(raw) <= visible * 2:
        return "***"
    return f"{raw[:visible]}…{raw[-visible:]}"


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def quality_for_timestamp(value: Any, *, stale_after_seconds: float, now: datetime) -> tuple[bool, float | None]:
    parsed = _parse_iso(value)
    if parsed is None:
        return True, None
    age = max(0.0, (now - parsed).total_seconds())
    return age > stale_after_seconds, age


def resolve_window(
    key: str,
    *,
    now: datetime | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    max_days: int = 90,
) -> DateWindow:
    tz = ZoneInfo(DISPLAY_TIMEZONE)
    local_now = (now or datetime.now(timezone.utc)).astimezone(tz)
    today = local_now.date()
    normalized = (key or "today").lower()
    if normalized == "today":
        start_day, end_day = today, today + timedelta(days=1)
    elif normalized == "yesterday":
        start_day, end_day = today - timedelta(days=1), today
    elif normalized in {"3d", "7d", "30d"}:
        days = int(normalized[:-1])
        start_day, end_day = today - timedelta(days=days - 1), today + timedelta(days=1)
    elif normalized == "all":
        start_day, end_day = ALL_TIME_START_DAY, today + timedelta(days=1)
    elif normalized == "custom":
        if not from_date or not to_date:
            raise DashboardQueryError("custom range requires from_date and to_date")
        try:
            start_day = date.fromisoformat(from_date)
            inclusive_end = date.fromisoformat(to_date)
        except ValueError as exc:
            raise DashboardQueryError("dates must use YYYY-MM-DD") from exc
        if inclusive_end < start_day:
            raise DashboardQueryError("to_date must not precede from_date")
        end_day = inclusive_end + timedelta(days=1)
    else:
        raise DashboardQueryError("unsupported range")
    if normalized != "all" and (end_day - start_day).days > max_days:
        raise DashboardQueryError(f"range exceeds {max_days} days")
    start_local = datetime.combine(start_day, time.min, tzinfo=tz)
    end_local = datetime.combine(end_day, time.min, tzinfo=tz)
    return DateWindow(start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), normalized)


DEAL_BTC_TEXT_FIELDS = (
    "btc_open_price_text", "btc_entry_price_text", "btc_entry_directional_delta_usd",
    "btc_exit_price_text", "btc_exit_directional_delta_usd",
)
DEAL_BTC_RAW_FIELDS = (
    "btc_open_tick_ts_ms", "btc_entry_ts_ms", "btc_entry_age_ms", "btc_gate_reason",
    "btc_gate_mode", "btc_entry_missing_reason", "btc_exit_ts_ms", "btc_exit_age_ms",
    "btc_exit_type", "btc_exit_missing_reason",
)


def _deal_btc_fields(row: dict[str, Any]) -> dict[str, Any]:
    """BTC (Chainlink) reference snapshot of a deal; None-valued before migration."""
    fields: dict[str, Any] = {
        name.removesuffix("_text"): number_value(decimal_value(row.get(name)))
        for name in DEAL_BTC_TEXT_FIELDS
    }
    fields.update({name: row.get(name) for name in DEAL_BTC_RAW_FIELDS})
    return fields


SPLIT_EXIT_LABELS = {"STOP_066": "STOP", "TAKE_PROFIT": "TP"}


def _split_exit_type(purposes: dict[str, float]) -> str | None:
    """STOP / TP / EMERGENCY (or "STOP+TP" when both sold shares)."""
    names: list[str] = []
    for purpose, shares in sorted(purposes.items(), key=lambda kv: -kv[1]):
        if shares <= 0:
            continue
        label = SPLIT_EXIT_LABELS.get(
            purpose, "EMERGENCY" if purpose.startswith("EMERGENCY") else purpose
        )
        if label not in names:
            names.append(label)
    return "+".join(names) or None


def deal_split_view(item: dict[str, Any], purposes: dict[str, float]) -> dict[str, Any] | None:
    """The two halves of a deal: shares sold by an exit and shares held.

    Split exits (2026-12-13): 10 shares bought, 5 managed by STOP 0.66 / TP
    0.96, 5 held to resolution. Works for any deal: a deal with no sale is
    all held, an old fully-stopped deal is all sold. Per-half result uses the
    deal's all-in buy cost per share (buy notional + buy fees). The held half
    pays $1/share on a won market and $0 on a lost one; it has no result
    until the market resolves.
    """
    buy = float(item.get("buy_size") or 0.0)
    if buy <= 1e-9:
        return None
    sold = max(0.0, float(item.get("sell_size") or 0.0))
    held = max(0.0, buy - sold)
    cost = (
        float(item.get("buy_notional_usd") or 0.0)
        + float(item.get("buy_fees_usd") or 0.0)
    ) / buy
    winner = str(item.get("market_outcome") or "").strip().upper()
    bought = [
        v.strip().upper() for v in str(item.get("outcomes") or "").split(",") if v.strip()
    ]
    held_result = None
    if winner and len(bought) == 1:
        held_result = "won" if bought[0] == winner else "lost"
    sold_pnl = None
    sold_price = None
    if sold > 1e-9:
        sold_price = float(item.get("sell_notional_usd") or 0.0) / sold
        sold_pnl = round(
            float(item.get("sell_notional_usd") or 0.0)
            - float(item.get("sell_fees_usd") or 0.0)
            - sold * cost,
            2,
        )
    held_pnl = None
    if held > 1e-6 and held_result is not None:
        held_pnl = round((held if held_result == "won" else 0.0) - held * cost, 2)
    return {
        "bought_shares": round(buy, 6),
        "sold_shares": round(sold, 6),
        "held_shares": round(held, 6),
        "is_split": sold > 1e-6 and held > 1e-6,
        "exit_type": _split_exit_type(purposes) if sold > 1e-9 else None,
        "sold_price": None if sold_price is None else round(sold_price, 4),
        "sold_pnl_usd": sold_pnl,
        "held_result": held_result if held > 1e-6 else None,
        "held_pnl_usd": held_pnl,
        "cost_per_share": round(cost, 4),
    }


class DashboardReadModel:
    def __init__(
        self,
        repo: LiveRepository,
        *,
        environment: str = "LIVE",
        execution_mode: str = "REAL_TRADING",
        market_stale_seconds: float = 5.0,
        query_timeout_seconds: float = 2.0,
    ):
        self.repo = repo
        self.environment = environment.upper()
        self.execution_mode = execution_mode.upper()
        self.market_stale_seconds = market_stale_seconds
        self.query_timeout_seconds = max(0.1, float(query_timeout_seconds))

    def _execute(self, sql: str, params: Iterable[Any], *, one: bool) -> Any:
        deadline = monotonic_time.monotonic() + self.query_timeout_seconds
        try:
            with self.repo.connect() as conn:
                conn.set_progress_handler(lambda: 1 if monotonic_time.monotonic() > deadline else 0, 10_000)
                cursor = conn.execute(sql, tuple(params))
                result = cursor.fetchone() if one else cursor.fetchall()
                conn.set_progress_handler(None, 0)
                return result
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                raise DashboardQueryError("dashboard query exceeded its time budget") from exc
            raise

    def _one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        return row_to_dict(self._execute(sql, params, one=True))

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [row_to_dict(row) or {} for row in self._execute(sql, params, one=False)]

    def cutover(self) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM live_dashboard_cutovers WHERE environment=?",
            (self.environment,),
        )

    def metadata(self) -> dict[str, Any]:
        cutover = self.cutover()
        return {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "timezone": DISPLAY_TIMEZONE,
            "environment": self.environment,
            "execution_mode": self.execution_mode,
            "cutover_at": cutover.get("cutover_at") if cutover else None,
            "source": "dashboard_read_model_v1",
            "verified": bool(cutover),
        }

    def _cutover_at(self) -> str | None:
        cutover = self.cutover()
        return str(cutover["cutover_at"]) if cutover else None

    def _latest_clean_reconciliation(self) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM live_reconciliation_runs WHERE status='ok' ORDER BY id DESC LIMIT 1"
        )

    def account_equity(self, *, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        cutover_at = self._cutover_at()
        if not cutover_at:
            unavailable = metric(None, quality="UNAVAILABLE", unit="USD", as_of=None, source="none", verified=False, reason="cutover is not configured")
            return {"cash": unavailable, "reserved": unavailable, "positions": unavailable, "claimable": unavailable, "total_equity": unavailable, "items": []}
        account = self._one(
            """
            SELECT * FROM live_account_snapshots
            WHERE environment=? AND execution_mode=?
              AND verification_status IN ('VERIFIED','RECONCILED')
              AND ingested_at>=?
            ORDER BY id DESC LIMIT 1
            """,
            (self.environment, self.execution_mode, cutover_at),
        )
        if account and decimal_value(account.get("balance_usd")) is not None:
            account_stale, _age = quality_for_timestamp(account.get("sampled_at"), stale_after_seconds=60, now=now)
            cash = metric(
                number_value(decimal_value(account.get("balance_usd"))),
                quality="STALE" if account_stale else "REAL", unit="USD",
                as_of=account.get("sampled_at"), source="account_snapshot",
                verified=True, stale=account_stale,
                reason="account snapshot older than 60 seconds" if account_stale else None,
            )
        else:
            cash = metric(None, quality="UNAVAILABLE", unit="USD", as_of=None, source="account_snapshot", verified=False, reason="no verified post-cutover account snapshot")
        intents = self._all(
            """
            SELECT i.*,
                   COALESCE((SELECT SUM(CAST(f.shares_text AS REAL)*CAST(f.price_text AS REAL))
                             FROM live_strategy_fills f WHERE f.intent_id=i.intent_id),0) AS filled_notional
            FROM live_strategy_intents i
            WHERE i.environment=? AND i.execution_mode=?
              AND i.verification_status IN ('VERIFIED','RECONCILED')
              AND COALESCE(i.ingested_at,i.created_at)>=?
              AND i.state IN ('RESERVED','SUBMITTING','SUBMITTED','LIVE','PARTIAL',
                              'RECONCILIATION_REQUIRED','CANCEL_REQUESTED','CANCEL_UNCERTAIN')
            ORDER BY i.created_at
            """,
            (self.environment, self.execution_mode, cutover_at),
        )
        reserved_value = Decimal("0")
        for intent in intents:
            cap = decimal_value(intent.get("max_spend_text")) or decimal_value(intent.get("requested_amount_text"))
            if cap is not None:
                reserved_value += max(Decimal("0"), cap - (decimal_value(intent.get("filled_notional")) or Decimal("0")))
        reconciliation = self._latest_clean_reconciliation()
        reconciliation_after_cutover = bool(reconciliation and str(reconciliation.get("finished_at") or "") >= cutover_at)
        reserved = metric(
            number_value(reserved_value) if intents or reconciliation_after_cutover else None,
            quality="REAL" if intents or reconciliation_after_cutover else "UNAVAILABLE",
            unit="USD", as_of=reconciliation.get("finished_at") if reconciliation else None,
            source="verified_open_intents", verified=bool(intents or reconciliation_after_cutover),
            reason=None if intents or reconciliation_after_cutover else "no post-cutover reconciliation proves zero open orders",
        )
        position_rows = self.open_positions(now=now)["items"]
        values = [decimal_value(item.get("conservative_value_usd")) for item in position_rows]
        positions_available = all(value is not None for value in values) and bool(position_rows or reconciliation_after_cutover)
        positions_value = sum((value or Decimal("0") for value in values), Decimal("0")) if positions_available else None
        positions_metric = metric(
            number_value(positions_value),
            quality="REAL" if positions_available else "UNAVAILABLE",
            unit="USD", as_of=max((str(item.get("price_as_of") or "") for item in position_rows), default=reconciliation.get("finished_at") if reconciliation else None),
            source="sellable_shares_x_best_bid", verified=positions_available,
            reason=None if positions_available else "best bid missing or stale",
        )
        claimable_rows = [item for item in position_rows if item.get("state") == "REDEEM_PENDING"]
        claimable_values = [decimal_value(item.get("claimable_value_usd")) for item in claimable_rows]
        claimable_available = bool(reconciliation_after_cutover) and all(value is not None for value in claimable_values)
        claimable_value = sum((value or Decimal("0") for value in claimable_values), Decimal("0")) if claimable_available else None
        claimable = metric(
            number_value(claimable_value), quality="REAL" if claimable_available else "UNAVAILABLE",
            unit="USD", as_of=reconciliation.get("finished_at") if reconciliation else None,
            source="verified_redeem_pending_positions", verified=claimable_available,
            reason=None if claimable_available else "claimable value is not verified post-cutover",
        )
        components = [cash, reserved, positions_metric, claimable]
        if all(component["value"] is not None and component["quality"] == "REAL" for component in components):
            total = sum((Decimal(str(component["value"])) for component in components), Decimal("0"))
            total_equity = metric(number_value(total), quality="REAL", unit="USD", as_of=self.metadata()["as_of"], source="cash+reserved+positions+claimable", verified=True)
        else:
            total_equity = metric(None, quality="UNAVAILABLE", unit="USD", as_of=self.metadata()["as_of"], source="cash+reserved+positions+claimable", verified=False, reason="one or more equity components are unavailable or stale")
        return {"cash": cash, "reserved": reserved, "positions": positions_metric, "claimable": claimable, "total_equity": total_equity, "items": position_rows}

    def open_positions(self, *, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        cutover_at = self._cutover_at()
        if not cutover_at:
            return {"items": [], "quality": "UNAVAILABLE", "reason": "cutover is not configured"}
        rows = self._all(
            """
            SELECT p.*,
                   (SELECT s.best_bid FROM live_market_snapshots s
                    WHERE s.asset_id=p.token_id ORDER BY s.id DESC LIMIT 1) AS current_best_bid,
                   (SELECT COALESCE(s.market_timestamp,s.received_at) FROM live_market_snapshots s
                    WHERE s.asset_id=p.token_id ORDER BY s.id DESC LIMIT 1) AS price_as_of
            FROM live_strategy_positions p
            WHERE p.environment=? AND p.execution_mode=?
              AND p.verification_status IN ('VERIFIED','RECONCILED','DERIVED_VERIFIED')
              AND COALESCE(p.ingested_at,p.created_at)>=?
              AND p.state IN ('OPEN','TP_OPEN','EXITING','EXIT_PENDING','PARTIALLY_EXITED',
                              'EXIT_RECONCILIATION_REQUIRED','DUST','REDEEM_PENDING')
            ORDER BY p.created_at DESC
            """,
            (self.environment, self.execution_mode, cutover_at),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            sellable = decimal_value(row.get("sellable_shares_text"))
            remaining = decimal_value(row.get("remaining_shares_text"))
            acquired = decimal_value(row.get("acquired_shares_text"))
            cost = decimal_value(row.get("cost_all_in_text"))
            best_bid = decimal_value(row.get("current_best_bid"))
            stale, age = quality_for_timestamp(row.get("price_as_of"), stale_after_seconds=self.market_stale_seconds, now=now)
            claimable_position = row.get("state") == "REDEEM_PENDING" and int(row.get("resolved_winner") or 0) == 1
            value = Decimal("0") if claimable_position else (sellable * best_bid if sellable is not None and best_bid is not None and not stale else None)
            attributed_cost = cost * remaining / acquired if cost is not None and remaining is not None and acquired and acquired > 0 else None
            unrealized = value - attributed_cost if value is not None and attributed_cost is not None else None
            claimable_value = remaining if claimable_position else None
            items.append({
                "position_id": masked(row.get("position_id")), "event_id": masked(row.get("event_id")),
                "outcome": row.get("outcome"), "state": row.get("state"),
                "remaining_shares": number_value(remaining), "sellable_shares": number_value(sellable),
                "average_entry_price": number_value(decimal_value(row.get("average_entry_price_text"))),
                "remaining_attributed_cost_usd": number_value(attributed_cost),
                "best_bid": number_value(best_bid), "price_as_of": row.get("price_as_of"),
                "price_age_seconds": age, "stale": stale,
                "conservative_value_usd": number_value(value),
                "unrealized_pnl_usd": number_value(unrealized),
                "claimable_value_usd": number_value(claimable_value),
                "quality": "REAL" if claimable_position else ("STALE" if stale else ("REAL" if value is not None else "UNAVAILABLE")),
                "verified": row.get("verification_status") in VERIFIED,
                "execution_mode": row.get("execution_mode"), "source": row.get("provenance_source"),
            })
        reconciliation = self._latest_clean_reconciliation()
        proved_empty = bool(reconciliation and str(reconciliation.get("finished_at") or "") >= cutover_at)
        quality = "REAL" if items or proved_empty else "UNAVAILABLE"
        return {"items": items, "quality": quality, "reason": None if quality == "REAL" else "no post-cutover reconciliation proves zero positions"}

    def open_orders(self, *, page: int = 1, page_size: int = 25) -> dict[str, Any]:
        page_size = max(1, min(page_size, 100)); page = max(1, page)
        cutover_at = self._cutover_at()
        if not cutover_at:
            return {"items": [], "page": page, "page_size": page_size, "total": 0, "quality": "UNAVAILABLE"}
        params = (self.environment, self.execution_mode, cutover_at)
        count = self._one(
            """SELECT COUNT(*) AS total FROM live_strategy_intents
               WHERE environment=? AND execution_mode=? AND COALESCE(ingested_at,created_at)>=?
                 AND verification_status IN ('VERIFIED','RECONCILED')
                 AND state IN ('RESERVED','SUBMITTING','SUBMITTED','LIVE','PARTIAL','RECONCILIATION_REQUIRED','CANCEL_REQUESTED','CANCEL_UNCERTAIN')""",
            params,
        ) or {"total": 0}
        rows = self._all(
            """SELECT * FROM live_strategy_intents
               WHERE environment=? AND execution_mode=? AND COALESCE(ingested_at,created_at)>=?
                 AND verification_status IN ('VERIFIED','RECONCILED')
                 AND state IN ('RESERVED','SUBMITTING','SUBMITTED','LIVE','PARTIAL','RECONCILIATION_REQUIRED','CANCEL_REQUESTED','CANCEL_UNCERTAIN')
               ORDER BY created_at DESC LIMIT ? OFFSET ?""",
            (*params, page_size, (page - 1) * page_size),
        )
        items = [{
            "intent_id": masked(row.get("intent_id")), "order_id": masked(row.get("remote_order_id")),
            "event_id": masked(row.get("event_id")), "side": row.get("side"), "action": row.get("action"),
            "purpose": row.get("purpose"), "state": row.get("state"), "order_type": row.get("order_type"),
            "requested_amount_usd": number_value(decimal_value(row.get("requested_amount_text"))),
            "requested_shares": number_value(decimal_value(row.get("requested_shares_text"))),
            "filled_shares": number_value(decimal_value(row.get("filled_shares_text"))),
            "limit_price": number_value(decimal_value(row.get("price_limit_text"))),
            "created_at": row.get("created_at"), "quality": "REAL", "verified": True,
        } for row in rows]
        total = int(count.get("total") or 0)
        reconciliation = self._latest_clean_reconciliation()
        proved_empty = bool(reconciliation and str(reconciliation.get("finished_at") or "") >= cutover_at)
        quality = "REAL" if total > 0 or proved_empty else "UNAVAILABLE"
        return {"items": items, "page": page, "page_size": page_size, "total": total, "quality": quality, "reason": None if quality == "REAL" else "no post-cutover reconciliation proves zero open orders"}

    def pnl_summary(self, window: DateWindow) -> dict[str, Any]:
        cutover_at = self._cutover_at()
        if not cutover_at:
            return {"quality": "UNAVAILABLE", "reason": "cutover is not configured"}
        start, end = window.sql(); start = max(start, cutover_at)
        rows = self._all(
            """SELECT realized_pnl_text,total_fees_text,fee_verification_status,fee_source,state,closed_at,final_reason
               FROM live_strategy_deals
               WHERE environment=? AND execution_mode=?
                 AND verification_status IN ('VERIFIED','RECONCILED','DERIVED_VERIFIED')
                 AND closed_at>=? AND closed_at<?""",
            (self.environment, self.execution_mode, start, end),
        )
        realized_values = [decimal_value(row.get("realized_pnl_text")) for row in rows]
        fee_values = [decimal_value(row.get("total_fees_text")) for row in rows]
        fees_complete = all(value is not None and row.get("fee_verification_status") == "VERIFIED" for row, value in zip(rows, fee_values))
        realized = sum((value or Decimal("0") for value in realized_values), Decimal("0"))
        fees = sum((value or Decimal("0") for value in fee_values), Decimal("0")) if fees_complete else None
        wins = sum(1 for value in realized_values if value is not None and value > 0)
        losses = sum(1 for value in realized_values if value is not None and value < 0)
        decided = wins + losses
        gross_profit = sum((value for value in realized_values if value is not None and value > 0), Decimal("0"))
        gross_loss = sum((-value for value in realized_values if value is not None and value < 0), Decimal("0"))
        return {
            "quality": "REAL" if fees_complete else "PARTIAL", "reason": None if fees_complete else "one or more verified fees are missing",
            "realized_pnl_usd": number_value(realized), "fees_usd": number_value(fees),
            "trade_count": len(rows), "wins": wins, "losses": losses,
            "win_rate_percent": (wins / decided * 100) if decided else None,
            "average_win_usd": number_value(gross_profit / wins) if wins else None,
            "average_loss_usd": number_value(gross_loss / losses) if losses else None,
            "profit_factor": number_value(gross_profit / gross_loss) if gross_loss else None,
            "timezone": DISPLAY_TIMEZONE, "range": window.key, "from": start, "to": end,
        }

    def pnl_timeseries(self, window: DateWindow) -> dict[str, Any]:
        start, end = window.sql(); cutover_at = self._cutover_at()
        if not cutover_at:
            return {"items": [], "quality": "UNAVAILABLE"}
        start = max(start, cutover_at)
        rows = self._all(
            """SELECT closed_at,realized_pnl_text,total_fees_text
               FROM live_strategy_deals
               WHERE environment=? AND execution_mode=?
                 AND verification_status IN ('VERIFIED','RECONCILED','DERIVED_VERIFIED')
                 AND closed_at>=? AND closed_at<? ORDER BY closed_at""",
            (self.environment, self.execution_mode, start, end),
        )
        tz = ZoneInfo(DISPLAY_TIMEZONE); buckets: dict[str, dict[str, Any]] = {}; cumulative = Decimal("0")
        for row in rows:
            stamp = _parse_iso(row.get("closed_at")); pnl = decimal_value(row.get("realized_pnl_text"))
            if stamp is None or pnl is None:
                continue
            key = stamp.astimezone(tz).date().isoformat(); cumulative += pnl
            bucket = buckets.setdefault(key, {"day": key, "realized_pnl_usd": 0.0, "trades": 0, "wins": 0, "losses": 0})
            bucket["realized_pnl_usd"] += float(pnl); bucket["trades"] += 1
            bucket["wins" if pnl > 0 else "losses" if pnl < 0 else "trades"] += 1 if pnl != 0 else 0
            bucket["cumulative_pnl_usd"] = float(cumulative)
        return {"items": list(buckets.values()), "quality": "REAL", "timezone": DISPLAY_TIMEZONE}

    def trade_history(self, window: DateWindow, *, page: int = 1, page_size: int = 25) -> dict[str, Any]:
        page_size = max(1, min(page_size, 100)); page = max(1, page)
        cutover_at = self._cutover_at()
        if not cutover_at:
            return {"items": [], "page": page, "page_size": page_size, "total": 0, "quality": "UNAVAILABLE"}
        start, end = window.sql(); start = max(start, cutover_at)
        params = (self.environment, self.execution_mode, start, end)
        count = self._one(
            """SELECT COUNT(*) total FROM live_strategy_deals WHERE environment=? AND execution_mode=?
               AND verification_status IN ('VERIFIED','RECONCILED','DERIVED_VERIFIED')
               AND COALESCE(closed_at,opened_at,created_at)>=? AND COALESCE(closed_at,opened_at,created_at)<?""", params,
        ) or {"total": 0}
        rows = self._all(
            """SELECT * FROM live_strategy_deals WHERE environment=? AND execution_mode=?
               AND verification_status IN ('VERIFIED','RECONCILED','DERIVED_VERIFIED')
               AND COALESCE(closed_at,opened_at,created_at)>=? AND COALESCE(closed_at,opened_at,created_at)<?
               ORDER BY COALESCE(closed_at,opened_at,created_at) DESC LIMIT ? OFFSET ?""",
            (*params, page_size, (page - 1) * page_size),
        )
        items = [{
            "deal_id": masked(row.get("deal_id")), "event_id": masked(row.get("event_id")),
            "outcome": row.get("outcome"), "state": row.get("state"), "opened_at": row.get("opened_at"),
            "closed_at": row.get("closed_at"), "realized_pnl_usd": number_value(decimal_value(row.get("realized_pnl_text"))),
            "fees_usd": number_value(decimal_value(row.get("total_fees_text"))), "final_reason": row.get("final_reason"),
            "quality": "REAL" if row.get("fee_verification_status") == "VERIFIED" else "PARTIAL", "verified": True,
            "fee_status": row.get("fee_verification_status"), "fee_source": row.get("fee_source"),
            "btc": _deal_btc_fields(row),
        } for row in rows]
        return {"items": items, "page": page, "page_size": page_size, "total": int(count.get("total") or 0), "quality": "REAL"}

    # ------------------------------------------------------------------ #
    # External Polymarket fill history (analytics-only; table populated
    # out-of-band by scripts.ingest_external_fills). "Deal" = every fill on
    # one condition_id. Cash-flow only: sell notional - buy notional - fees;
    # NOT realized P&L (no resolution / redemption payout).
    # ------------------------------------------------------------------ #
    def _external_ready(self) -> bool:
        return bool(self._one("SELECT name FROM sqlite_master WHERE type='table' AND name='external_fills'"))

    def _exit_audit_enrichment(
        self, condition_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Per-condition stop-exit root-cause overlay for the deal table.

        Isolated from the money aggregates: the newest exit-audit episode per
        condition_id is looked up separately and merged in Python, so the
        external_fills SUM()s are never touched. Returns {} if the trader has
        not created the table yet (pre-deploy dashboards).
        """
        ids = [c for c in dict.fromkeys(condition_ids) if c]
        if not ids or not self._one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='live_strategy_exit_audit'"
        ):
            return {}
        columns = {
            str(row.get("name"))
            for row in self._all(
                "PRAGMA table_info(live_strategy_exit_audit)"
            )
        }
        # Parity columns land with the entry-liquidity migration; degrade to the
        # base overlay until the trader has restarted onto it.
        parity = "submit_depth_at_066_text" in columns
        parity_select = (
            """,
                   submit_best_ask_text, submit_best_bid_size_text,
                   submit_depth_at_066_text, submit_depth_at_060_text,
                   submit_depth_at_055_text, submit_depth_at_046_text,
                   full_ladder_captured_synchronously"""
            if parity
            else ""
        )
        placeholders = ",".join("?" for _ in ids)
        rows = self._all(
            f"""
            SELECT condition_id, root_cause, primary_cause, exit_outcome,
                   technical_behavior, detection_latency_ms, execution_latency_ms,
                   settlement_wait, evidence_quality, deep_capture,
                   cross_best_bid_text, submit_best_bid_text, min_bid_seen_text,
                   expected_vwap_at_submit_text, expected_fillable_shares_text,
                   actual_fill_vwap_text, loss_fill_text,
                   stop_to_submit_latency_ms, frame_to_submit_ms{parity_select},
                   ROW_NUMBER() OVER (
                       PARTITION BY condition_id
                       ORDER BY episode_seq DESC, created_at DESC
                   ) AS rn
            FROM live_strategy_exit_audit
            WHERE condition_id IN ({placeholders})
            """,
            tuple(ids),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            if int(row.get("rn") or 0) != 1:
                continue
            out[str(row.get("condition_id"))] = {
                "exit_root_cause": row.get("root_cause"),
                "exit_primary_cause": row.get("primary_cause"),
                "exit_technical_behavior": row.get("technical_behavior"),
                "exit_analysis_outcome": row.get("exit_outcome"),
                "exit_detection_ms": row.get("detection_latency_ms"),
                "exit_execution_ms": row.get("execution_latency_ms"),
                "exit_settlement_wait": bool(row.get("settlement_wait")),
                "exit_evidence_quality": row.get("evidence_quality"),
                "exit_deep_capture": bool(row.get("deep_capture")),
                "stop_trigger_bid": number_value(
                    decimal_value(row.get("cross_best_bid_text"))
                ),
                "stop_submit_bid": number_value(
                    decimal_value(row.get("submit_best_bid_text"))
                ),
                "stop_submit_ask": number_value(
                    decimal_value(row.get("submit_best_ask_text"))
                ),
                "stop_min_bid_seen": number_value(
                    decimal_value(row.get("min_bid_seen_text"))
                ),
                "stop_submit_bid_size": number_value(
                    decimal_value(row.get("submit_best_bid_size_text"))
                ),
                "stop_submit_depth_066": number_value(
                    decimal_value(row.get("submit_depth_at_066_text"))
                ),
                "stop_submit_depth_060": number_value(
                    decimal_value(row.get("submit_depth_at_060_text"))
                ),
                "stop_submit_depth_055": number_value(
                    decimal_value(row.get("submit_depth_at_055_text"))
                ),
                "stop_submit_depth_046": number_value(
                    decimal_value(row.get("submit_depth_at_046_text"))
                ),
                "stop_expected_vwap": number_value(
                    decimal_value(row.get("expected_vwap_at_submit_text"))
                ),
                "stop_expected_fillable": number_value(
                    decimal_value(row.get("expected_fillable_shares_text"))
                ),
                "stop_actual_vwap": number_value(
                    decimal_value(row.get("actual_fill_vwap_text"))
                ),
                "stop_loss_fill": number_value(
                    decimal_value(row.get("loss_fill_text"))
                ),
                "stop_to_submit_ms": row.get("stop_to_submit_latency_ms"),
                "stop_frame_to_submit_ms": row.get("frame_to_submit_ms"),
                "stop_ladder_synchronous": bool(
                    row.get("full_ladder_captured_synchronously")
                ),
            }
        return out

    def _entry_liquidity_enrichment(
        self, condition_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Per-condition entry-liquidity overlay for the deal table.

        The newest entry-audit row per condition_id, merged in Python next to
        the exit overlay. Returns {} if the trader has not created the columns
        yet (pre-deploy dashboards).
        """
        ids = [c for c in dict.fromkeys(condition_ids) if c]
        if not ids or not self._one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='live_strategy_entry_audit'"
        ):
            return {}
        columns = {
            str(row.get("name"))
            for row in self._all(
                "PRAGMA table_info(live_strategy_entry_audit)"
            )
        }
        if "sim_exit_vwap_text" not in columns:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._all(
            f"""
            SELECT condition_id,
                   submit_best_bid_text, signal_best_bid_text,
                   submit_best_ask_text, submit_spread_text, submit_book_age_ms,
                   depth_at_066_text, depth_at_060_text, depth_at_055_text,
                   depth_at_046_text, sim_exit_shares_text, sim_exit_vwap_text,
                   sim_exit_method, sim_exit_fillable_shares_text,
                   sim_exit_worst_price_text, sim_exit_slippage_text,
                   sim_exit_buffers_json, entry_liquidity_phase_primary,
                   entry_liquidity_evidence_quality,
                   entry_liquidity_deep_capture,
                   full_ladder_captured_synchronously,
                   ROW_NUMBER() OVER (
                       PARTITION BY condition_id
                       ORDER BY created_at DESC
                   ) AS rn
            FROM live_strategy_entry_audit
            WHERE condition_id IN ({placeholders})
            """,
            tuple(ids),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            if int(row.get("rn") or 0) != 1:
                continue
            buffers: dict[str, Any] = {}
            try:
                buffers = json.loads(row.get("sim_exit_buffers_json") or "{}")
            except (TypeError, ValueError):
                buffers = {}

            def _buf(multiple: str, key: str) -> float | None:
                entry = buffers.get(multiple) or {}
                return number_value(decimal_value(entry.get(key)))

            out[str(row.get("condition_id"))] = {
                "entry_best_bid": number_value(
                    decimal_value(
                        row.get("submit_best_bid_text")
                        or row.get("signal_best_bid_text")
                    )
                ),
                "entry_best_ask": number_value(
                    decimal_value(row.get("submit_best_ask_text"))
                ),
                "entry_spread": number_value(
                    decimal_value(row.get("submit_spread_text"))
                ),
                "entry_book_age_ms": row.get("submit_book_age_ms"),
                "entry_depth_066": number_value(
                    decimal_value(row.get("depth_at_066_text"))
                ),
                "entry_depth_060": number_value(
                    decimal_value(row.get("depth_at_060_text"))
                ),
                "entry_depth_055": number_value(
                    decimal_value(row.get("depth_at_055_text"))
                ),
                "entry_depth_046": number_value(
                    decimal_value(row.get("depth_at_046_text"))
                ),
                "entry_sim_exit_shares": number_value(
                    decimal_value(row.get("sim_exit_shares_text"))
                ),
                "entry_sim_exit_vwap": number_value(
                    decimal_value(row.get("sim_exit_vwap_text"))
                ),
                "entry_sim_exit_method": row.get("sim_exit_method"),
                "entry_sim_exit_fillable_1x": number_value(
                    decimal_value(row.get("sim_exit_fillable_shares_text"))
                ),
                "entry_sim_exit_worst_price": number_value(
                    decimal_value(row.get("sim_exit_worst_price_text"))
                ),
                "entry_sim_exit_slippage": number_value(
                    decimal_value(row.get("sim_exit_slippage_text"))
                ),
                "entry_sim_exit_fillable_3x": _buf("3", "fillable_shares"),
                "entry_sim_exit_fillable_5x": _buf("5", "fillable_shares"),
                "entry_sim_exit_vwap_5x": _buf("5", "vwap"),
                "entry_liquidity_phase": row.get(
                    "entry_liquidity_phase_primary"
                ),
                "entry_liquidity_quality": row.get(
                    "entry_liquidity_evidence_quality"
                ),
                "entry_liquidity_deep_capture": bool(
                    row.get("entry_liquidity_deep_capture")
                ),
                "entry_liquidity_synchronous": bool(
                    row.get("full_ladder_captured_synchronously")
                ),
            }
        return out

    def _btc_enrichment(self, event_slugs: list[str]) -> dict[str, dict[str, Any]]:
        """Per-event BTC (Chainlink) reference overlay for the deal table.

        A deal's event_id is the event slug of its external fills. Returns {}
        until the trader has migrated the BTC deal columns.
        """
        slugs = [s for s in dict.fromkeys(event_slugs) if s]
        if not slugs:
            return {}
        columns = {
            str(row.get("name"))
            for row in self._all("PRAGMA table_info(live_strategy_deals)")
        }
        if "btc_open_price_text" not in columns:
            return {}
        placeholders = ",".join("?" for _ in slugs)
        rows = self._all(
            f"""
            SELECT event_id, outcome,
                   {",".join(DEAL_BTC_TEXT_FIELDS + DEAL_BTC_RAW_FIELDS)}
            FROM live_strategy_deals
            WHERE event_id IN ({placeholders})
            """,
            tuple(slugs),
        )
        enrichment = {
            str(row.get("event_id")): {"btc": _deal_btc_fields(row)} for row in rows
        }
        sides = {str(row.get("event_id")): row.get("outcome") for row in rows}
        self._fill_resolution_close(enrichment, sides)
        return enrichment

    def _fill_resolution_close(
        self,
        enrichment: dict[str, dict[str, Any]],
        sides: dict[str, Any] | None = None,
    ) -> None:
        """BTC move of a held-to-resolution deal, from the per-event reference.

        Polymarket settles a BTC 5m market on the Chainlink 60 s TWAP: close
        TWAP against open TWAP (priceToBeat). The trader's own exit point is
        the spot tick at close, and it is missing whenever no exit was
        recorded (NO_EXIT_FILL, or BTC_CLOSE_PRICE_NO_TICK after a restart).
        The spot close can sit on the other side of the open from the TWAP,
        so the column showed a loss on a won deal and the reverse.

        live_btc_event_reference keeps both TWAPs, so every deal that was
        held to resolution (exit type RESOLUTION, or no exit recorded at all)
        shows: exit price = close TWAP, open = open TWAP, and the move in the
        deal's favour = (close - open) for YES/Up, (open - close) for NO/Down.
        Its sign always matches the market outcome. Deals that exited by a
        sell (STOP, TP, ...) keep their recorded values.
        """
        sides = sides or {}
        held = [
            event_id for event_id, item in enrichment.items()
            if item["btc"].get("btc_exit_type") in ("RESOLUTION", None, "")
        ]
        if not held:
            return
        exists = self._all(
            "SELECT 1 AS ok FROM sqlite_master WHERE type='table' "
            "AND name='live_btc_event_reference'"
        )
        if not exists:
            return
        placeholders = ",".join("?" for _ in held)
        refs = self._all(
            f"""
            SELECT event_id, open_twap_text, close_twap_text, close_twap_ts_ms,
                   close_price_text, close_tick_ts_ms
            FROM live_btc_event_reference
            WHERE event_id IN ({placeholders})
            """,
            tuple(held),
        )
        for ref in refs:
            event_id = str(ref.get("event_id"))
            btc = enrichment[event_id]["btc"]
            open_twap = number_value(decimal_value(ref.get("open_twap_text")))
            close_twap = number_value(decimal_value(ref.get("close_twap_text")))
            side = str(sides.get(event_id) or "").upper()
            direction = 1 if side in ("YES", "UP") else -1 if side in ("NO", "DOWN") else 0
            if open_twap is not None and close_twap is not None and direction:
                btc["btc_exit_type"] = "RESOLUTION"
                btc["btc_exit_missing_reason"] = None
                btc["btc_exit_age_ms"] = None
                btc["btc_open_price"] = open_twap
                btc["btc_exit_price"] = close_twap
                btc["btc_exit_directional_delta_usd"] = round(
                    (close_twap - open_twap) * direction, 2
                )
                btc["btc_exit_source"] = "EVENT_CLOSE_TWAP"
                continue
            # No complete TWAP pair: only fill a missing resolution close.
            if btc.get("btc_exit_type") != "RESOLUTION" or btc.get("btc_exit_price") is not None:
                continue
            spot = number_value(decimal_value(ref.get("close_price_text")))
            close = close_twap if close_twap is not None else spot
            if close is None:
                continue
            btc["btc_exit_price"] = close
            btc["btc_exit_source"] = (
                "EVENT_CLOSE_TWAP" if close_twap is not None else "EVENT_CLOSE_SPOT"
            )
            if btc.get("btc_open_price") is None:
                btc["btc_open_price"] = open_twap

    def _excursion_enrichment(
        self, event_slugs: list[Any]
    ) -> dict[str, dict[str, Any]]:
        """Per-deal excursion measured by the trader (POSITION_EXCURSION
        timeline rows, one per position, since 2026-12-15): lowest bid,
        worst 5-share sale while BTC was against us, BTC's furthest point
        against us. Uses the timeline (event_id) index."""
        slugs = [str(s) for s in dict.fromkeys(event_slugs) if s]
        if not slugs:
            return {}
        placeholders = ",".join("?" for _ in slugs)
        rows = self._all(
            f"""
            SELECT event_id, parameters_json FROM live_audit_timeline
            WHERE event_id IN ({placeholders}) AND reason_code='POSITION_EXCURSION'
            ORDER BY id
            """,
            tuple(slugs),
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                params = json.loads(row.get("parameters_json") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(params, dict):
                continue
            out[str(row.get("event_id"))] = {
                "min_bid": number_value(params.get("min_bid")),
                "min_bid_at": params.get("min_bid_at"),
                "worst_sell5_vwap": number_value(params.get("worst_sell5_vwap")),
                "worst_sell5_at": params.get("worst_sell5_at"),
                "worst_sell5_btc_price": number_value(params.get("worst_sell5_btc_price")),
                "worst_sell5_method": params.get("worst_sell5_method"),
                "sell_size": number_value(params.get("sell_size")),
                "btc_extreme_delta_usd": number_value(params.get("btc_extreme_delta_usd")),
                "btc_extreme_price": number_value(params.get("btc_extreme_price")),
                "btc_extreme_at": params.get("btc_extreme_at"),
                "btc_open_price": number_value(params.get("btc_open_price")),
                "against_samples": params.get("against_samples"),
                "samples": params.get("samples"),
            }
        return out

    def _exit_purpose_enrichment(
        self, condition_ids: list[str]
    ) -> dict[str, dict[str, float]]:
        """Shares sold per exit purpose (STOP_066 / TAKE_PROFIT / EMERGENCY_*)
        of each deal, from the trader's filled EXIT / TP intents."""
        ids = [c for c in dict.fromkeys(condition_ids) if c]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._all(
            f"""
            SELECT condition_id, purpose,
                   SUM(CAST(filled_shares_text AS REAL)) AS shares
            FROM live_strategy_intents
            WHERE condition_id IN ({placeholders})
              AND action IN ('EXIT','TP')
              AND CAST(filled_shares_text AS REAL) > 0
            GROUP BY condition_id, purpose
            """,
            tuple(ids),
        )
        out: dict[str, dict[str, float]] = {}
        for row in rows:
            out.setdefault(str(row.get("condition_id")), {})[
                str(row.get("purpose") or "")
            ] = float(row.get("shares") or 0.0)
        return out

    def _market_outcome_enrichment(
        self, condition_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Winning outcome label ("Up"/"Down") of each resolved deal market.

        Source: live_markets.winning_outcome, set when the market resolves.
        Unresolved markets get no entry (the UI shows "—").
        """
        ids = [c for c in dict.fromkeys(condition_ids) if c]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._all(
            f"""
            SELECT condition_id, winning_outcome
            FROM live_markets
            WHERE condition_id IN ({placeholders})
              AND market_resolved=1
              AND COALESCE(winning_outcome,'')<>''
            """,
            tuple(ids),
        )
        return {
            str(row.get("condition_id")): {"market_outcome": str(row.get("winning_outcome"))}
            for row in rows
        }

    def _external_floor(self) -> str:
        override = os.environ.get("EXTERNAL_FILLS_SINCE")
        if override:
            return override
        return self.repo.get_state("dashboard_cutover_at", "") or ""

    def external_deal_history(self, window: DateWindow, *, page: int = 1, page_size: int = 25) -> dict[str, Any]:
        page_size = max(1, min(page_size, EXTERNAL_DEALS_MAX_PAGE_SIZE)); page = max(1, page)
        if not self._external_ready():
            return {"items": [], "page": page, "page_size": page_size, "total": 0,
                    "quality": "UNAVAILABLE", "reason": "external fills are not initialised"}
        start, end = window.sql()
        floor = self._external_floor()
        if floor:
            start = max(start, floor)
        count = self._one(
            """SELECT COUNT(*) AS total FROM (
                   SELECT condition_id FROM external_fills
                   WHERE matched_at>=? AND matched_at<? GROUP BY condition_id)""",
            (start, end),
        ) or {"total": 0}
        # `seq` is a permanent, all-time ordinal (1 = the very first deal ever,
        # post-floor) — independent of the date window/pagination — so it stays
        # stable across ranges and pages.
        rows = self._all(
            """WITH deal_rank AS (
                   SELECT condition_id,
                          ROW_NUMBER() OVER (ORDER BY MIN(matched_at) ASC, condition_id ASC) AS seq
                   FROM external_fills
                   WHERE matched_at>=?
                   GROUP BY condition_id
               ),
               redemptions AS (
                   SELECT condition_id, SUM(payout_usd) AS redeemed_usd, COUNT(*) AS redemption_count
                   FROM external_redemptions
                   GROUP BY condition_id
               )
               SELECT ef.condition_id AS condition_id,
                      dr.seq AS seq,
                      MAX(ef.event_slug)   AS event_slug,
                      MAX(ef.market_title) AS market_title,
                      MIN(ef.matched_at)   AS first_action_at,
                      MAX(ef.matched_at)   AS last_action_at,
                      COUNT(*)             AS action_count,
                      SUM(CASE WHEN ef.side='BUY'  THEN ef.size         ELSE 0 END) AS buy_size,
                      SUM(CASE WHEN ef.side='SELL' THEN ef.size         ELSE 0 END) AS sell_size,
                      SUM(CASE WHEN ef.side='BUY'  THEN ef.notional_usd ELSE 0 END) AS buy_notional,
                      SUM(CASE WHEN ef.side='SELL' THEN ef.notional_usd ELSE 0 END) AS sell_notional,
                      SUM(COALESCE(ef.fee_usd,0)) AS fees_usd,
                      SUM(CASE WHEN ef.side='BUY'  THEN COALESCE(ef.fee_usd,0) ELSE 0 END) AS buy_fees_usd,
                      SUM(CASE WHEN ef.side='SELL' THEN COALESCE(ef.fee_usd,0) ELSE 0 END) AS sell_fees_usd,
                      COALESCE(MAX(red.redeemed_usd),0)     AS redeemed_usd,
                      COALESCE(MAX(red.redemption_count),0) AS redemption_count,
                      SUM(CASE WHEN ef.side='SELL' THEN ef.notional_usd ELSE -ef.notional_usd END)
                          - SUM(COALESCE(ef.fee_usd,0)) + COALESCE(MAX(red.redeemed_usd),0) AS cash_flow_usd,
                      GROUP_CONCAT(DISTINCT ef.outcome) AS outcomes,
                      SUM(CASE WHEN ef.fee_usd IS NULL THEN 1 ELSE 0 END) AS fee_gaps
               FROM external_fills ef
               JOIN deal_rank dr ON dr.condition_id = ef.condition_id
               LEFT JOIN redemptions red ON red.condition_id = ef.condition_id
               WHERE ef.matched_at>=? AND ef.matched_at<?
               GROUP BY ef.condition_id, dr.seq
               ORDER BY MAX(ef.matched_at) DESC
               LIMIT ? OFFSET ?""",
            (floor or "0000", start, end, page_size, (page - 1) * page_size),
        )
        condition_ids = [
            row.get("condition_id") for row in rows if row.get("condition_id")
        ]
        enrichment = self._exit_audit_enrichment(condition_ids)
        entry_enrichment = self._entry_liquidity_enrichment(condition_ids)
        btc_enrichment = self._btc_enrichment([row.get("event_slug") for row in rows])
        outcome_enrichment = self._market_outcome_enrichment(condition_ids)
        exit_purposes = self._exit_purpose_enrichment(condition_ids)
        excursions = self._excursion_enrichment([row.get("event_slug") for row in rows])
        items = []
        for row in rows:
            buy_size = float(row.get("buy_size") or 0.0)
            sell_size = float(row.get("sell_size") or 0.0)
            net_size = buy_size - sell_size
            fee_gaps = int(row.get("fee_gaps") or 0)
            redemption_count = int(row.get("redemption_count") or 0)
            state = "REDEEMED" if redemption_count > 0 else ("CLOSED" if abs(net_size) < 1e-6 else "OPEN")
            item = {
                "seq": int(row.get("seq") or 0),
                "deal_key": masked(row.get("condition_id")),
                "event_slug": row.get("event_slug"),
                "market_title": row.get("market_title"),
                "first_action_at": row.get("first_action_at"),
                "last_action_at": row.get("last_action_at"),
                "action_count": int(row.get("action_count") or 0),
                "outcomes": row.get("outcomes"),
                "buy_size": buy_size,
                "sell_size": sell_size,
                "net_size": net_size,
                "buy_notional_usd": number_value(row.get("buy_notional")),
                "sell_notional_usd": number_value(row.get("sell_notional")),
                "fees_usd": number_value(row.get("fees_usd")),
                "buy_fees_usd": number_value(row.get("buy_fees_usd")),
                "sell_fees_usd": number_value(row.get("sell_fees_usd")),
                "redeemed_usd": number_value(row.get("redeemed_usd")),
                "cash_flow_usd": number_value(row.get("cash_flow_usd")),
                "state": state,
                "quality": "REAL" if fee_gaps == 0 else "PARTIAL",
                "verified": True,
                "market_outcome": None,
            }
            item.update(outcome_enrichment.get(row.get("condition_id"), {}))
            item.update(enrichment.get(row.get("condition_id"), {}))
            item.update(entry_enrichment.get(row.get("condition_id"), {}))
            item.update(btc_enrichment.get(row.get("event_slug"), {}))
            item["excursion"] = excursions.get(row.get("event_slug"))
            item["split"] = deal_split_view(
                item, exit_purposes.get(row.get("condition_id"), {})
            )
            items.append(item)
        return {
            "items": items, "page": page, "page_size": page_size,
            "total": int(count.get("total") or 0), "quality": "REAL",
            "timezone": DISPLAY_TIMEZONE, "range": window.key, "from": start, "to": end,
        }

    def external_summary(self, window: DateWindow) -> dict[str, Any]:
        if not self._external_ready():
            return {"quality": "UNAVAILABLE", "reason": "external fills are not initialised"}
        start, end = window.sql()
        floor = self._external_floor()
        if floor:
            start = max(start, floor)
        row = self._one(
            """WITH redemptions AS (
                   SELECT condition_id, SUM(payout_usd) AS redeemed_usd
                   FROM external_redemptions GROUP BY condition_id
               ),
               deals AS (
                   SELECT ef.condition_id,
                          SUM(CASE WHEN ef.side='SELL' THEN ef.notional_usd ELSE -ef.notional_usd END)
                              - SUM(COALESCE(ef.fee_usd,0)) + COALESCE(MAX(red.redeemed_usd),0) AS cash_flow_usd,
                          SUM(COALESCE(ef.fee_usd,0))       AS fees_usd,
                          SUM(CASE WHEN ef.fee_usd IS NULL THEN 1 ELSE 0 END) AS fee_gaps
                   FROM external_fills ef
                   LEFT JOIN redemptions red ON red.condition_id = ef.condition_id
                   WHERE ef.matched_at>=? AND ef.matched_at<?
                   GROUP BY ef.condition_id)
               SELECT COUNT(*) AS deal_count,
                      SUM(CASE WHEN cash_flow_usd>0 THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN cash_flow_usd<0 THEN 1 ELSE 0 END) AS losses,
                      SUM(CASE WHEN cash_flow_usd>0 THEN cash_flow_usd  ELSE 0 END) AS gross_profit,
                      SUM(CASE WHEN cash_flow_usd<0 THEN -cash_flow_usd ELSE 0 END) AS gross_loss,
                      SUM(fees_usd)      AS fees_usd,
                      SUM(cash_flow_usd) AS total_cash_flow_usd,
                      SUM(fee_gaps)      AS fee_gaps
               FROM deals""",
            (start, end),
        ) or {}
        wins = int(row.get("wins") or 0)
        losses = int(row.get("losses") or 0)
        decided = wins + losses
        gross_profit = decimal_value(row.get("gross_profit")) or Decimal("0")
        gross_loss = decimal_value(row.get("gross_loss")) or Decimal("0")
        fee_gaps = int(row.get("fee_gaps") or 0)
        return {
            "quality": "REAL" if fee_gaps == 0 else "PARTIAL",
            "reason": None if fee_gaps == 0 else "one or more fills have no fee rate",
            "deal_count": int(row.get("deal_count") or 0), "wins": wins, "losses": losses,
            "win_rate_percent": (wins / decided * 100) if decided else None,
            "average_win_usd": number_value(gross_profit / wins) if wins else None,
            "average_loss_usd": number_value(gross_loss / losses) if losses else None,
            "profit_factor": number_value(gross_profit / gross_loss) if gross_loss else None,
            "fees_usd": number_value(row.get("fees_usd")),
            "total_cash_flow_usd": number_value(row.get("total_cash_flow_usd")),
            "timezone": DISPLAY_TIMEZONE, "range": window.key, "from": start, "to": end,
        }

    def markets(self, *, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        rows = self._all(
            """SELECT event_id,yes_best_bid,yes_best_ask,no_best_bid,no_best_ask,
                      market_timestamp,market_received_at,accepting_orders,market_resolved,
                      verification_status,environment,execution_mode,provenance_source
               FROM live_markets WHERE event_id LIKE 'btc-updown-5m-%'
               ORDER BY updated_at DESC LIMIT 250"""
        )
        candidates: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            match = _EVENT_RE.search(str(row.get("event_id") or ""))
            if match:
                candidates.append((int(match.group(1)), row))
        current_epoch = int(now.timestamp())
        current = next((item for epoch, item in candidates if epoch <= current_epoch < epoch + 300), None)
        future = sorted(((epoch, item) for epoch, item in candidates if epoch > current_epoch), key=lambda value: value[0])
        next_item = future[0][1] if future else None
        def present(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None:
                return None
            match = _EVENT_RE.search(str(row.get("event_id") or "")); start = int(match.group(1)) if match else None
            as_of = row.get("market_timestamp") or row.get("market_received_at")
            stale, age = quality_for_timestamp(as_of, stale_after_seconds=self.market_stale_seconds, now=now)
            verified = row.get("verification_status") in VERIFIED and row.get("environment") == self.environment
            return {
                "event_id": masked(row.get("event_id")), "starts_at": datetime.fromtimestamp(start, timezone.utc).isoformat() if start else None,
                "ends_at": datetime.fromtimestamp(start + 300, timezone.utc).isoformat() if start else None,
                "yes": {"best_bid": row.get("yes_best_bid"), "best_ask": row.get("yes_best_ask")},
                "no": {"best_bid": row.get("no_best_bid"), "best_ask": row.get("no_best_ask")},
                "accepting_orders": bool(row.get("accepting_orders")), "resolved": bool(row.get("market_resolved")),
                "as_of": as_of, "age_seconds": age, "stale": stale,
                "quality": "STALE" if stale else ("REAL" if verified else "PARTIAL"),
                "verified": verified, "source": row.get("provenance_source") or "market_store",
            }
        return {"current": present(current), "next": present(next_item), "quality": "REAL" if current else "UNAVAILABLE"}

    def recent_activity(self, *, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(limit, 100)); cutover_at = self._cutover_at()
        if not cutover_at:
            return {"items": [], "quality": "UNAVAILABLE"}
        rows = self._all(
            """SELECT occurred_at,severity,category,component,requested_action,reason_code,
                      result_status,verification_status,provenance_source
               FROM live_audit_timeline INDEXED BY idx_live_timeline_time
               WHERE environment=? AND execution_mode=? AND ingested_at>=?
               ORDER BY id DESC LIMIT ?""",
            (self.environment, self.execution_mode, cutover_at, limit),
        )
        return {"items": [{
            "occurred_at": row.get("occurred_at"), "severity": row.get("severity"),
            "category": row.get("category"), "component": row.get("component"),
            "action": row.get("requested_action"), "reason": row.get("reason_code"),
            "result": row.get("result_status"), "quality": "REAL" if row.get("verification_status") in VERIFIED else "PARTIAL",
            "source": row.get("provenance_source"),
        } for row in rows], "quality": "REAL"}

    def alerts(self) -> dict[str, Any]:
        rows = self._all(
            """SELECT id,status,severity,alert_type,reason_code,message,
                      entity_type,entity_id,first_seen_at,last_seen_at,
                      occurrence_count,recurrence_count,reopened_at,
                      notification_status,notification_attempts,
                      notification_sent_at,notification_last_error
               FROM live_alerts WHERE active=1 AND status='OPEN'
               ORDER BY CASE severity WHEN 'CRITICAL' THEN 0
                        WHEN 'ERROR' THEN 1 WHEN 'WARNING' THEN 2 ELSE 3 END,
                        last_seen_at DESC LIMIT 100"""
        )
        return {"items": rows, "quality": "REAL"}

    def health(
        self,
        trader_status: dict[str, Any] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        observed_now = now or datetime.now(timezone.utc)
        state_rows = self._all(
            "SELECT key,value,updated_at FROM live_system_state WHERE key IN ("
            "'kill_switch','pause_entries','strategy_readiness','strategy_block_reason',"
            "'reconciliation_readiness','reconciliation_block_reason','order_heartbeat_status',"
            "'market_ws_status','user_ws_status','last_successful_reconciliation_at',"
            "'pause_state','pause_owner','pause_cause','release_policy','pause_generation',"
            "'pause_acquired_at','recovery_status','recovery_engine_status',"
            "'recovery_blockers_json','pause_eligible_since','recovery_last_action',"
            "'recovery_last_result','last_auto_recovery_at',"
            "'operator_action_required','operator_action_reason',"
            "'global_entry_halt_required','global_entry_halt_reason',"
            "'incident_scope','quarantined_positions_count','quarantine_last_at',"
            "'auto_repair_last_at','auto_repair_count_24h')"
        )
        states = {
            str(row["key"]): {
                "value": row["value"], "updated_at": row["updated_at"]
            }
            for row in state_rows
        }
        trader_available = bool(trader_status)
        pause_entries = (
            states.get("pause_entries", {}).get("value") == "true"
        )
        release_policy = states.get("release_policy", {}).get(
            "value", "MANUAL_ONLY"
        )
        trading_status = (
            "TRADING" if not pause_entries
            else "MANUAL_HALT"
            if release_policy == "MANUAL_ONLY"
            else "TRANSIENT_BLOCK"
        )
        quarantine_state_count = int(
            states.get("quarantined_positions_count", {}).get(
                "value", "0"
            ) or 0
        )
        classification = (
            "GLOBAL_MANUAL_HARD_STOP"
            if pause_entries and release_policy == "MANUAL_ONLY"
            else "TRANSIENT_GLOBAL_BLOCK"
            if pause_entries
            else "SCOPED_QUARANTINE"
            if quarantine_state_count
            else "NONE"
        )
        last_success = states.get(
            "last_successful_reconciliation_at", {}
        ).get("value")
        _stale, reconciliation_age = quality_for_timestamp(
            last_success, stale_after_seconds=300.0, now=observed_now
        )
        latest_run = self._one(
            "SELECT id,started_at,finished_at,status,gaps_count,error "
            "FROM live_reconciliation_runs ORDER BY id DESC LIMIT 1"
        )
        running = self._one(
            "SELECT COUNT(*) AS running_count,"
            "COALESCE(SUM(CASE WHEN julianday(started_at)<"
            "julianday('now','-5 minutes') THEN 1 ELSE 0 END),0) "
            "AS stuck_running_count FROM live_reconciliation_runs "
            "WHERE status='running'"
        ) or {"running_count": 0, "stuck_running_count": 0}
        quarantine_rows = self._all(
            "SELECT quarantine_id,incident_scope,position_id,token_id,"
            "event_id,reason_code,operator_action_required,"
            "global_entry_halt_required,first_seen_at,last_seen_at "
            "FROM live_quarantines WHERE status='OPEN' "
            "ORDER BY last_seen_at DESC LIMIT 100"
        )
        quarantines = []
        for row in quarantine_rows:
            _unused_stale, age = quality_for_timestamp(
                row.get("first_seen_at"),
                stale_after_seconds=float("inf"),
                now=observed_now,
            )
            quarantines.append({**row, "age_seconds": age})
        runtime_recovery = (trader_status or {}).get("recovery") or {}
        return {
            "trader_service": (
                "RUNNING" if trader_available else "STOPPED"
            ),
            "dashboard_service": "RUNNING",
            "kill_switch": (
                states.get("kill_switch", {}).get("value") == "true"
            ),
            "trading_status": trading_status,
            "pause_entries": pause_entries,
            "strategy_readiness": (
                states.get("strategy_readiness", {}).get(
                    "value", "UNKNOWN"
                )
                if trader_available else "STOPPED"
            ),
            "strategy_block_reason": states.get(
                "strategy_block_reason", {}
            ).get("value", ""),
            "reconciliation_readiness": (
                states.get("reconciliation_readiness", {}).get(
                    "value", "UNKNOWN"
                )
                if trader_available else "STALE"
            ),
            "reconciliation_block_reason": states.get(
                "reconciliation_block_reason", {}
            ).get("value", ""),
            "order_heartbeat": (
                states.get("order_heartbeat_status", {}).get(
                    "value", "UNKNOWN"
                )
                if trader_available else "STOPPED"
            ),
            "market_websocket": (
                states.get("market_ws_status", {}).get("value", "UNKNOWN")
                if trader_available else "STOPPED"
            ),
            "user_websocket": (
                states.get("user_ws_status", {}).get("value", "UNKNOWN")
                if trader_available else "STOPPED"
            ),
            "operator": {
                "action_required": (
                    states.get("operator_action_required", {}).get("value")
                    == "true"
                ),
                "reason": states.get(
                    "operator_action_reason", {}
                ).get("value", ""),
            },
            "global_halt": {
                "required": (
                    states.get(
                        "global_entry_halt_required", {}
                    ).get("value") == "true"
                ),
                "reason": states.get(
                    "global_entry_halt_reason", {}
                ).get("value", ""),
            },
            "incident_scope": states.get("incident_scope", {}).get(
                "value", "NONE"
            ),
            "quarantine": {
                "count": len(quarantines),
                "state_count": quarantine_state_count,
                "last_at": states.get("quarantine_last_at", {}).get(
                    "value", ""
                ),
                "items": quarantines,
            },
            "reconciliation": {
                "readiness": (
                    states.get("reconciliation_readiness", {}).get(
                        "value", "UNKNOWN"
                    )
                    if trader_available else "STALE"
                ),
                "last_successful_at": last_success,
                "success_age_seconds": reconciliation_age,
                "last_run": latest_run,
                "running_count": int(running.get("running_count") or 0),
                "stuck_running_count": int(
                    running.get("stuck_running_count") or 0
                ),
            },
            "auto_repair": {
                "last_at": states.get("auto_repair_last_at", {}).get(
                    "value", ""
                ),
                "count_24h": int(
                    states.get("auto_repair_count_24h", {}).get(
                        "value", "0"
                    ) or 0
                ),
            },
            "recovery": {
                "cause": states.get("pause_cause", {}).get("value", ""),
                "classification": classification,
                "release_policy": release_policy,
                "stability": {
                    "eligible_since": states.get(
                        "pause_eligible_since", {}
                    ).get("value", ""),
                    "runtime_elapsed_ms": runtime_recovery.get(
                        "stability_elapsed_ms"
                    ),
                    "runtime_target_ms": runtime_recovery.get(
                        "stability_target_ms"
                    ),
                },
                "last_action": states.get(
                    "recovery_last_action", {}
                ).get("value", ""),
                "last_result": states.get(
                    "recovery_last_result", {}
                ).get("value", ""),
            },
            "last_reconciliation": last_success,
            "auto_recovery": (
                runtime_recovery
                or {
                    "auto_recovery_status": states.get(
                        "recovery_status", {}
                    ).get("value", "UNKNOWN"),
                    "engine_status": states.get(
                        "recovery_engine_status", {}
                    ).get("value", "UNKNOWN"),
                    "pause_state": states.get("pause_state", {}).get(
                        "value", "UNKNOWN"
                    ),
                    "owner": states.get("pause_owner", {}).get(
                        "value", "NONE"
                    ),
                    "cause": states.get("pause_cause", {}).get(
                        "value", ""
                    ),
                    "release_policy": release_policy,
                    "generation": int(
                        states.get("pause_generation", {}).get(
                            "value", "0"
                        ) or 0
                    ),
                    "acquired_at": states.get(
                        "pause_acquired_at", {}
                    ).get("value", ""),
                    "eligible_since": states.get(
                        "pause_eligible_since", {}
                    ).get("value", ""),
                    "current_blockers": json.loads(
                        states.get("recovery_blockers_json", {}).get(
                            "value", "[]"
                        )
                    ),
                    "last_recovery_action": states.get(
                        "recovery_last_action", {}
                    ).get("value", ""),
                    "last_recovery_result": states.get(
                        "recovery_last_result", {}
                    ).get("value", ""),
                    "last_auto_recovery_at": states.get(
                        "last_auto_recovery_at", {}
                    ).get("value", ""),
                }
            ),
            "quality": "REAL",
            "as_of": observed_now.isoformat(),
        }

    def freshness(self, trader_status: dict[str, Any] | None = None) -> dict[str, Any]:
        health = self.health(trader_status)
        now = datetime.now(timezone.utc)
        sources = {
            "account": self._one("SELECT sampled_at AS as_of FROM live_account_snapshots ORDER BY id DESC LIMIT 1"),
            "market": self._one("SELECT COALESCE(market_timestamp,market_received_at,updated_at) AS as_of FROM live_markets ORDER BY updated_at DESC LIMIT 1"),
            "reconciliation": {"as_of": health.get("last_reconciliation")},
        }
        limits = {"account": 60.0, "market": self.market_stale_seconds, "reconciliation": 30.0}
        items: dict[str, Any] = {}
        for name, row in sources.items():
            as_of = (row or {}).get("as_of")
            stale, age = quality_for_timestamp(as_of, stale_after_seconds=limits[name], now=now)
            available = age is not None
            items[name] = {
                "as_of": as_of, "freshness_seconds": age,
                "stale": stale if available else True,
                "quality": "STALE" if available and stale else "REAL" if available else "UNAVAILABLE",
                "verified": available, "source": f"{name}_state",
            }
        if not trader_status:
            for name in ("market", "reconciliation"):
                items[name]["stale"] = True
                items[name]["quality"] = "STALE" if items[name]["as_of"] else "UNAVAILABLE"
        quality = (
            "REAL" if all(item["quality"] == "REAL" for item in items.values())
            else "STALE" if any(item["quality"] == "STALE" for item in items.values())
            else "UNAVAILABLE"
        )
        return {"items": items, "quality": quality, "as_of": now.isoformat(), "stale": quality != "REAL"}

    def overview(self, window: DateWindow, *, trader_status: dict[str, Any] | None = None) -> dict[str, Any]:
        account = self.account_equity(); pnl = self.pnl_summary(window)
        cutover_at = self._cutover_at()
        cumulative = self.pnl_summary(DateWindow(_parse_iso(cutover_at) or window.start_utc, datetime.now(timezone.utc) + timedelta(seconds=1), "since_cutover")) if cutover_at else {"quality": "UNAVAILABLE"}
        positions = self.open_positions(); orders = self.open_orders(page_size=10)
        return {
            "meta": self.metadata(), "account": account, "pnl": pnl, "pnl_cumulative": cumulative,
            "positions": positions, "orders": orders, "markets": self.markets(),
            "activity": self.recent_activity(limit=10), "alerts": self.alerts(),
            "health": self.health(trader_status),
        }
