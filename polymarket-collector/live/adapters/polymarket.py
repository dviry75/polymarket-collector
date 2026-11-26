from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import asyncio
import logging
from time import monotonic
from typing import Any, Callable, Protocol

from eth_account import Account
import httpx

from .base import TradingAdapter
from ..config import LiveConfig
from ..data_api import fetch_all_async
from ..api_observability import PriorityRequestObserver, RequestPriority
from ..order_attempts import OrderAttemptRecorder, StartedAttempt
from ..order_book import canonical_decimal, decimal_value
from ..protocol_version import (
    ASSET_TYPE_CONDITIONAL_V1,
    asset_protocol_version,
    conditional_asset_type,
    normalize_protocol_version,
)
from ..secrets import (
    EnvSecretProvider,
    GoogleSecretManagerProvider,
    PrivateKeySecretProvider,
    SecretProvider,
)
from ..strategy import fee_amount
from ..strategy_repository import sanitize


logger = logging.getLogger(__name__)


PUSD_SCALE = Decimal("1000000")
WALLET_TYPES = {
    0: "EOA",
    1: "POLY_PROXY",
    2: "GNOSIS_SAFE",
    3: "DEPOSIT_WALLET",
}


def _dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _dump(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dump(item) for item in value]
    if isinstance(value, Decimal):
        return canonical_decimal(value)
    return value


def _d(value: Any) -> Decimal:
    return decimal_value(value) or Decimal("0")


def _is_confirmed_fak_zero_fill(message: str) -> bool:
    lowered = " ".join(str(message).lower().replace("_", " ").split())
    if "fak" not in lowered:
        return False
    return any(
        marker in lowered
        for marker in (
            "no orders found to match",
            "no match",
            "not filled",
            "zero fill",
            "zero execution",
        )
    )


class SecureClientLike(Protocol):
    wallet: Any
    signer: Any
    wallet_type: Any

    async def get_balance_allowance(self, **kwargs: Any) -> Any: ...
    async def create_market_order(self, **kwargs: Any) -> Any: ...
    async def create_limit_order(self, **kwargs: Any) -> Any: ...
    async def post_order(self, signed_order: Any) -> Any: ...
    async def get_order(self, **kwargs: Any) -> Any: ...
    def list_open_orders(self, **kwargs: Any) -> Any: ...
    def list_account_trades(self, **kwargs: Any) -> Any: ...
    def list_positions(self, **kwargs: Any) -> Any: ...
    async def cancel_order(self, **kwargs: Any) -> Any: ...
    async def cancel_orders(self, **kwargs: Any) -> Any: ...
    async def cancel_market_orders(self, **kwargs: Any) -> Any: ...
    async def redeem_positions(self, **kwargs: Any) -> Any: ...


class RealPolymarketTradingAdapter(TradingAdapter):
    """Unified SDK adapter with explicit allowance preflight and no auto-approval path."""

    name = "polymarket"

    def __init__(
        self,
        config: LiveConfig,
        *,
        secret_provider: SecretProvider | None = None,
        secure_client: SecureClientLike | None = None,
        public_client: Any | None = None,
        attempt_recorder: OrderAttemptRecorder | None = None,
    ):
        self.config = config
        self.secret_provider = secret_provider or (
            PrivateKeySecretProvider(
                GoogleSecretManagerProvider(
                    config.google_project_id,
                    config.google_secret_prefix,
                    config.google_private_key_secret_version,
                ),
                EnvSecretProvider(),
            )
            if config.google_project_id
            else EnvSecretProvider()
        )
        self._secure_client = secure_client
        self._public_client = public_client
        self.attempt_recorder = attempt_recorder
        self._client_lock = asyncio.Lock()
        self._request_observer = PriorityRequestObserver()
        self.identity: dict[str, Any] = {
            "status": "NOT_INITIALIZED",
            "signer": None,
            "wallet": None,
            "wallet_type": None,
        }

    @staticmethod
    def _attempt_result_status(result: dict[str, Any]) -> str:
        if result.get("success") is True:
            return "SUCCESS"
        status = str(result.get("status") or "").lower()
        if status == "rejected":
            return "REJECTED"
        if status in {"unknown", "uncertain", "delayed", "pending"}:
            return "UNKNOWN"
        return "FAILED"

    @staticmethod
    def _safe_journal_value(value: Any) -> str:
        return str(sanitize(value if value is not None else ""))[:500]

    def _start_attempt(
        self, operation: str, request: dict[str, Any]
    ) -> StartedAttempt | None:
        if self.attempt_recorder is None:
            return None
        try:
            return self.attempt_recorder.start(operation, request)
        except Exception as exc:
            logger.critical(
                "POLYMARKET_AUDIT_PERSISTENCE_FAILED operation=%s event=%s "
                "intent=%s purpose=%s exception=%s message=%s",
                operation,
                self._safe_journal_value(request.get("event_id")),
                self._safe_journal_value(
                    request.get("intent_id") or request.get("idempotency_key")
                ),
                self._safe_journal_value(request.get("purpose")),
                type(exc).__name__,
                self._safe_journal_value(str(exc)),
            )
            return None

    def _finish_attempt(
        self,
        started: StartedAttempt | None,
        *,
        result: dict[str, Any],
        response: Any = None,
        exception: BaseException | None = None,
        result_status: str | None = None,
    ) -> None:
        if started is None or self.attempt_recorder is None:
            return
        try:
            hashes = result.get("transaction_hashes") or []
            self.attempt_recorder.result(
                started,
                result_status=result_status or self._attempt_result_status(result),
                success=result.get("success"),
                normalized=result,
                response=response,
                exception=exception,
                error_code=result.get("failure_reason"),
                remote_order_id=result.get("polymarket_order_id"),
                transaction_hash=(
                    result.get("transaction_hash")
                    or (hashes[0] if hashes else None)
                ),
            )
        except Exception as exc:
            logger.critical(
                "POLYMARKET_AUDIT_PERSISTENCE_FAILED operation=%s event=%s "
                "intent=%s purpose=%s exception=%s message=%s",
                started.operation,
                self._safe_journal_value(started.request.get("event_id")),
                self._safe_journal_value(
                    started.request.get("intent_id")
                    or started.request.get("idempotency_key")
                ),
                self._safe_journal_value(started.request.get("purpose")),
                type(exc).__name__,
                self._safe_journal_value(str(exc)),
            )

    def _journal_failed_operation(
        self,
        operation: str,
        request: dict[str, Any],
        result: dict[str, Any],
        exception: BaseException | None = None,
    ) -> None:
        logger.error(
            "POLYMARKET_ORDER_FAILED operation=%s event=%s intent=%s position=%s "
            "purpose=%s remote_order_id=%s exception=%s message=%s",
            operation,
            self._safe_journal_value(request.get("event_id")),
            self._safe_journal_value(
                request.get("intent_id") or request.get("idempotency_key")
            ),
            self._safe_journal_value(request.get("position_id")),
            self._safe_journal_value(request.get("purpose")),
            self._safe_journal_value(
                result.get("polymarket_order_id") or request.get("remote_order_id")
            ),
            type(exception).__name__ if exception is not None else "",
            self._safe_journal_value(
                str(exception)
                if exception is not None
                else result.get("message") or result.get("failure_reason")
            ),
        )

    def _secret(self, name: str) -> str:
        try:
            value = self.secret_provider.get_secret(name)
        except Exception as exc:
            raise RuntimeError(f"Secret Manager access failed for {name}: {type(exc).__name__}") from exc
        if not value:
            raise RuntimeError(f"required secret is missing: {name}")
        return value.strip()

    async def _client(self) -> SecureClientLike:
        if self._secure_client is not None:
            return self._secure_client
        if not (
            self.config.real_submission_armed()
            or self.config.private_signing_readiness_enabled
        ):
            raise RuntimeError("private signing was not requested for this execution mode")
        async with self._client_lock:
            if self._secure_client is not None:
                return self._secure_client
            from polymarket import ApiKeyCreds, AsyncSecureClient

            private_key = self._secret("POLYMARKET_PRIVATE_KEY")
            api_key = self._secret("POLYMARKET_API_KEY")
            api_secret = self._secret("POLYMARKET_API_SECRET")
            passphrase = self._secret("POLYMARKET_API_PASSPHRASE")
            derived_signer = Account.from_key(private_key).address
            if (
                self.config.signer_address
                and derived_signer.lower() != self.config.signer_address.lower()
            ):
                self.identity["status"] = "SIGNER_MISMATCH"
                raise RuntimeError("signer address does not match configured expected signer")
            wallet = self.config.funder_address or self.config.profile_address or None
            if not wallet:
                raise RuntimeError("configured account wallet/funder address is missing")
            credentials = ApiKeyCreds(
                apiKey=api_key, secret=api_secret, passphrase=passphrase
            )
            if self.config.real_submission_armed():
                client = await AsyncSecureClient.create(
                    private_key=private_key,
                    wallet=wallet,
                    credentials=credentials,
                )
            else:
                # Explicit readiness must never deploy or mutate a wallet.
                client = await AsyncSecureClient._create(
                    private_key=private_key,
                    wallet=wallet,
                    credentials=credentials,
                    validate_credentials=True,
                )
            actual_wallet = str(client.wallet)
            actual_signer = str(client.signer)
            actual_type = str(client.wallet_type)
            expected_type = WALLET_TYPES.get(self.config.signature_type)
            if actual_signer.lower() != derived_signer.lower():
                raise RuntimeError("SDK signer identity mismatch")
            if actual_wallet.lower() != wallet.lower():
                raise RuntimeError("SDK wallet identity mismatch")
            if expected_type and actual_type != expected_type:
                raise RuntimeError("SDK wallet type mismatch")
            self.identity = {
                "status": "VERIFIED",
                "signer": actual_signer,
                "wallet": actual_wallet,
                "wallet_type": actual_type,
            }
            self._secure_client = client
            return client

    async def _public(self) -> Any:
        if self._public_client is None:
            from polymarket import AsyncPublicClient

            self._public_client = AsyncPublicClient()
        return self._public_client

    async def identity_preflight(self) -> dict[str, Any]:
        try:
            await self._client()
            return dict(self.identity)
        except Exception as exc:
            return {
                **self.identity,
                "status": self.identity.get("status")
                if self.identity.get("status") != "NOT_INITIALIZED"
                else "FAILED",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def get_closed_only_mode(self) -> dict[str, Any]:
        try:
            closed_only = bool(await (await self._client()).get_closed_only_mode())
            return {
                "status": "CLOSED_ONLY" if closed_only else "FULL_TRADING",
                "closed_only": closed_only,
            }
        except Exception as exc:
            return {
                "status": "FAILED", "closed_only": None,
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }

    async def get_market_info(self, condition_id: str) -> dict[str, Any]:
        public = await self._public()
        pages = public.list_markets(condition_ids=[condition_id], page_size=1)
        page = await pages.first_page()
        if not page.items:
            return {"condition_id": condition_id, "status": "not_found"}
        payload = _dump(page.items[0])
        return {**payload, "condition_id": condition_id, "source": "polymarket-client"}

    async def get_order_book(self, token_id: str) -> dict[str, Any]:
        public = await self._public()
        book = await self._request_observer.call(
            "book.order_book",
            RequestPriority.MARKET_DATA,
            lambda: public.get_order_book(token_id=token_id),
        )
        payload = _dump(book)
        payload.setdefault("asset_id", token_id)
        payload["source"] = "polymarket-client"
        return payload

    async def _balance_allowance(
        self, *, asset_type: str, token_id: str | None = None,
        priority: RequestPriority = RequestPriority.RECONCILIATION,
    ) -> dict[str, Any]:
        if asset_type == ASSET_TYPE_CONDITIONAL_V1 and token_id:
            # V2 positions live in the PositionManager ledger and are queried
            # as CONDITIONAL-V2; a CONDITIONAL query would report zero shares.
            asset_type = conditional_asset_type(token_id)
        client = await self._client()
        result = await self._request_observer.call(
            "collateral.balance_allowance",
            priority,
            lambda: client.get_balance_allowance(
                asset_type=asset_type, token_id=token_id
            ),
        )
        payload = _dump(result)
        balance_raw = int(payload.get("balance") or 0)
        allowances = {
            str(address): int(amount)
            for address, amount in (payload.get("allowances") or {}).items()
        }
        return {
            "status": "ok",
            "asset_type": asset_type,
            "token_id": token_id,
            "balance_raw": balance_raw,
            "balance_text": canonical_decimal(Decimal(balance_raw) / PUSD_SCALE),
            "allowances_raw": allowances,
            "minimum_allowance_raw": min(allowances.values()) if allowances else 0,
        }

    async def get_balance(self) -> dict[str, Any]:
        payload = await self._balance_allowance(asset_type="COLLATERAL")
        return {
            "status": payload["status"],
            "balance_usd": payload["balance_text"],
            "balance_raw": payload["balance_raw"],
        }

    async def get_allowances(self) -> dict[str, Any]:
        payload = await self._balance_allowance(asset_type="COLLATERAL")
        return {
            "status": payload["status"],
            "allowance_usd": canonical_decimal(
                Decimal(payload["minimum_allowance_raw"]) / PUSD_SCALE
            ),
            "allowances_raw": payload["allowances_raw"],
        }

    async def get_collateral_snapshot(self) -> dict[str, Any]:
        payload = await self._balance_allowance(asset_type="COLLATERAL")
        return {
            "balance": {
                "status": payload["status"],
                "balance_usd": payload["balance_text"],
                "balance_raw": payload["balance_raw"],
            },
            "allowances": {
                "status": payload["status"],
                "allowance_usd": canonical_decimal(
                    Decimal(payload["minimum_allowance_raw"]) / PUSD_SCALE
                ),
                "allowances_raw": payload["allowances_raw"],
            },
        }

    def request_health(self) -> dict[str, Any]:
        return self._request_observer.health()

    async def get_open_orders(self) -> list[dict[str, Any]]:
        client = await self._client()

        async def collect() -> list[dict[str, Any]]:
            pages = client.list_open_orders()
            return [
                self._normalize_order(order)
                async for order in pages.iter_items()
            ]

        return await self._request_observer.call(
            "orders.open", RequestPriority.RECONCILIATION, collect
        )

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        try:
            client = await self._client()
            result = await self._request_observer.call(
                "orders.status",
                RequestPriority.ORDER_STATE,
                lambda: client.get_order(order_id=order_id),
            )
        except Exception as exc:
            if "404" in str(exc) or "not found" in str(exc).lower():
                return None
            raise
        return self._normalize_order(result)

    async def get_trades(self) -> list[dict[str, Any]]:
        """Full account trade history.

        Retained for the operator-triggered recovery commands that genuinely
        need the whole ledger. Reconciliation uses get_trades_page() so its
        cost tracks new activity instead of lifetime activity.
        """
        client = await self._client()

        async def collect() -> list[dict[str, Any]]:
            pages = client.list_account_trades()
            return [
                self._normalize_trade(trade)
                async for trade in pages.iter_items()
            ]

        return await self._request_observer.call(
            "trades.full_history", RequestPriority.RECONCILIATION, collect
        )

    async def get_trades_page(
        self,
        *,
        after: str | None = None,
        before: str | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of account trades, filtered server-side by match time.

        ``after``/``before`` are unix-second strings; the CLOB /data/trades
        contract takes them as integers and the SDK forwards them verbatim.
        Pages are driven one at a time (rather than via iter_items()) because
        the SDK paginator loops unconditionally on whatever cursor the server
        returns, and the caller needs page-level guardrails.
        """
        paginator = (await self._client()).list_account_trades(
            after=after, before=before
        )
        if cursor:
            paginator = paginator.from_cursor(cursor)
        page = await self._request_observer.call(
            "trades.page",
            RequestPriority.RECONCILIATION,
            paginator.first_page,
        )
        return {
            "trades": [self._normalize_trade(trade) for trade in page.items],
            "has_more": bool(page.has_more),
            "next_cursor": page.next_cursor,
        }

    async def get_positions(self) -> list[dict[str, Any]]:
        # Public Data API v2 (the SDK's list_positions still targets retired v1).
        # Default status OPEN is the held-token superset, resolved-unredeemed
        # winners included -- the same set v1 /positions served.
        async def collect() -> list[dict[str, Any]]:
            async with httpx.AsyncClient(timeout=20) as http:
                rows = await fetch_all_async(
                    http,
                    self.config.data_api_host,
                    "/positions",
                    {
                        "user": self.config.funder_address or self.config.profile_address,
                        "limit": 500,
                    },
                    parse_float=Decimal,
                )
            return [self._normalize_position(row) for row in rows]

        return await self._request_observer.call(
            "positions.list", RequestPriority.RECONCILIATION, collect
        )

    async def _assert_allowance(
        self,
        *,
        side: str,
        token_id: str,
        requested_amount: Decimal,
        requested_shares: Decimal,
    ) -> None:
        asset_type = "COLLATERAL" if side == "BUY" else "CONDITIONAL"
        payload = await self._balance_allowance(
            asset_type=asset_type,
            token_id=token_id if asset_type == "CONDITIONAL" else None,
            priority=(
                RequestPriority.ENTRY if side == "BUY" else RequestPriority.EXIT
            ),
        )
        required = requested_amount if side == "BUY" else requested_shares
        required_raw = int((required * PUSD_SCALE).to_integral_value(rounding="ROUND_CEILING"))
        if payload["balance_raw"] < required_raw:
            raise RuntimeError("INSUFFICIENT_BALANCE")
        if not payload["allowances_raw"] or payload["minimum_allowance_raw"] < required_raw:
            # Do not call place_*: those methods perform automatic allowance recovery.
            raise RuntimeError("INSUFFICIENT_ALLOWANCE_APPROVAL_REQUIRED")

    async def create_order(
        self,
        order: dict[str, Any],
        *,
        pre_post_guard: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        started_monotonic = monotonic()
        if not self.config.real_submission_armed():
            return {
                "success": False,
                "status": "blocked",
                "failure_reason": "REAL_SUBMISSION_NOT_ARMED",
            }
        if not order.get("durable_intent_reserved"):
            return {
                "success": False,
                "status": "blocked",
                "failure_reason": "DURABLE_INTENT_REQUIRED",
            }
        side = str(order.get("side") or "").upper()
        token_id = str(order.get("token_id") or "")
        order_type = str(order.get("order_type") or "").upper()
        expected_protocol = order.get("protocol_version")
        if expected_protocol not in (None, ""):
            # The SDK signs for CTF Exchange or ExchangeV3 by the asset-ID
            # namespace; never sign when that disagrees with the market.
            if normalize_protocol_version(expected_protocol) != asset_protocol_version(token_id):
                return {
                    "success": False,
                    "status": "blocked",
                    "submission_state": "NOT_SUBMITTED",
                    "failure_reason": "PROTOCOL_VERSION_MISMATCH",
                }
        requested_amount = _d(order.get("requested_amount_usd"))
        requested_shares = _d(order.get("requested_size"))
        if side == "BUY":
            max_price = _d(order.get("max_price"))
            max_tokens = _d(order.get("max_tokens"))
            max_spend = _d(order.get("max_spend"))
            if (
                max_tokens <= 0
                or max_tokens > self.config.max_trade_tokens
                or max_price <= 0
                or requested_amount > max_tokens * max_price
                or max_spend > self.config.max_trade_amount_usd
            ):
                return {
                    "success": False,
                    "status": "blocked",
                    "failure_reason": "CANARY_EXPOSURE_CAP_EXCEEDED",
                }
        attempt = self._start_attempt("CREATE_ORDER", order)
        post_started = False
        try:
            await self._assert_allowance(
                side=side,
                token_id=token_id,
                requested_amount=requested_amount,
                requested_shares=requested_shares,
            )
            client = await self._client()
            if order_type == "FAK":
                if side == "BUY":
                    # P0-B: Polymarket's CLOB has no minimum-fill-price / price
                    # band / maker-only constraint for a BUY. A marketable limit
                    # BUY at ``max_price`` fills against every resting ask at or
                    # below it, so a book that collapsed while the request was in
                    # flight can fill far under the signalled price and it is a
                    # valid ("price improved") execution. The mitigation is
                    # layered in the strategy runtime: tight signal TTL +
                    # pre-submission revalidation + post-fill invalid-entry
                    # liquidation. There is deliberately no fake band here.
                    signed = await client.create_limit_order(
                        token_id=token_id,
                        price=canonical_decimal(_d(order.get("max_price"))),
                        size=canonical_decimal(max_tokens),
                        side="BUY",
                    )
                    if isinstance(signed, dict):
                        signed = {**signed, "order_type": "FAK"}
                    else:
                        signed = replace(signed, order_type="FAK")
                    maker_amount = getattr(signed, "maker_amount", None)
                    taker_amount = getattr(signed, "taker_amount", None)
                    if (
                        maker_amount is not None
                        and taker_amount is not None
                        and (
                            int(maker_amount) > int(self.config.max_trade_amount_usd * PUSD_SCALE)
                            or int(taker_amount) > int(self.config.max_trade_tokens * PUSD_SCALE)
                        )
                    ):
                        raise RuntimeError("SIGNED_CANARY_CAP_EXCEEDED")
                elif side == "SELL":
                    signed = await client.create_market_order(
                        token_id=token_id,
                        side="SELL",
                        shares=canonical_decimal(requested_shares),
                        min_price=canonical_decimal(_d(order.get("min_price"))),
                        order_type="FAK",
                    )
                else:
                    raise ValueError("invalid order side")
            elif order_type == "GTC" and side == "SELL":
                signed = await client.create_limit_order(
                    token_id=token_id,
                    price=canonical_decimal(_d(order.get("requested_price"))),
                    size=canonical_decimal(requested_shares),
                    side="SELL",
                )
            else:
                raise ValueError("unsupported order contract")
            is_entry_buy = (
                side == "BUY"
                and str(order.get("purpose") or "").upper() == "ENTRY"
            )
            elapsed_ms = int((monotonic() - started_monotonic) * 1000)
            if (
                is_entry_buy
                and elapsed_ms > self.config.entry_order_submit_deadline_ms
            ):
                result = {
                    "success": False,
                    "status": "blocked",
                    "submission_state": "NOT_SUBMITTED",
                    "failure_reason": "ENTRY_ORDER_DEADLINE_EXCEEDED",
                    "create_order_elapsed_ms": elapsed_ms,
                }
                self._finish_attempt(attempt, result=result)
                return result
            if is_entry_buy and pre_post_guard is not None:
                guard_result = pre_post_guard()
                if not guard_result.get("ok"):
                    result = {
                        "success": False,
                        "status": "blocked",
                        "submission_state": "NOT_SUBMITTED",
                        "failure_reason": (
                            guard_result.get("reason")
                            or "ENTRY_FINAL_REVALIDATION_NOT_READY"
                        ),
                        "create_order_elapsed_ms": elapsed_ms,
                        **{
                            key: value for key, value in guard_result.items()
                            if key not in {"ok", "reason"}
                        },
                    }
                    self._finish_attempt(attempt, result=result)
                    return result
            post_started = True
            response = await self._request_observer.call(
                "orders.post",
                (
                    RequestPriority.EXIT
                    if side == "SELL"
                    else RequestPriority.ENTRY
                ),
                lambda: client.post_order(signed),
            )
            normalized = self._normalize_response(response)
            normalized["submission_state"] = "RESPONSE_RECEIVED"
            if (
                order_type == "FAK"
                and normalized.get("status") == "rejected"
                and not normalized.get("polymarket_order_id")
                and _is_confirmed_fak_zero_fill(
                    f"{normalized.get('failure_reason') or ''} "
                    f"{normalized.get('message') or ''}"
                )
            ):
                normalized["failure_reason"] = "FAK_NOT_FILLED"
            self._finish_attempt(
                attempt, result=normalized, response=_dump(response)
            )
            if not normalized.get("success"):
                self._journal_failed_operation(
                    "CREATE_ORDER", order, normalized
                )
            return normalized
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            if order_type == "FAK" and _is_confirmed_fak_zero_fill(message):
                result = {
                    "success": False,
                    "status": "rejected",
                    "failure_reason": "FAK_NOT_FILLED",
                    "message": message[:300],
                    "submission_state": "CONFIRMED_TERMINAL",
                }
            else:
                status = (
                    "blocked"
                    if (
                        not post_started
                        and ("ALLOWANCE" in message or "BALANCE" in message)
                    )
                    else "unknown"
                )
                result = {
                    "success": False,
                    "status": status,
                    "failure_reason": message[:300],
                    "submission_state": (
                        "NOT_SUBMITTED"
                        if not post_started
                        else "UNKNOWN_AFTER_SUBMISSION"
                    ),
                }
            self._finish_attempt(
                attempt, result=result, exception=exc
            )
            self._journal_failed_operation(
                "CREATE_ORDER", order, result, exception=exc
            )
            return result

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        return await self.cancel_order_with_context(order_id)

    async def cancel_order_with_context(
        self, order_id: str | None, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not self.config.real_submission_armed():
            return {
                "success": False,
                "status": "blocked",
                "failure_reason": "REAL_MANAGEMENT_NOT_ARMED",
            }
        request = {**(context or {}), "remote_order_id": order_id}
        attempt = self._start_attempt("CANCEL_ORDER", request)
        if not order_id:
            result = {
                "success": False,
                "status": "failed_precondition",
                "failure_reason": "REMOTE_ORDER_ID_MISSING",
            }
            self._finish_attempt(
                attempt, result=result,
                result_status="FAILED_PRECONDITION",
            )
            self._journal_failed_operation(
                "CANCEL_ORDER", request, result
            )
            return result
        try:
            response = await (await self._client()).cancel_order(
                order_id=order_id
            )
            payload = _dump(response)
            canceled = set(payload.get("canceled") or [])
            not_canceled = payload.get("not_canceled") or {}
            result = {
                "success": order_id in canceled and not not_canceled,
                "status": (
                    "cancelled" if order_id in canceled else "uncertain"
                ),
                "canceled": sorted(canceled),
                "not_canceled": not_canceled,
            }
            self._finish_attempt(
                attempt, result=result, response=payload
            )
            if not result.get("success"):
                self._journal_failed_operation(
                    "CANCEL_ORDER", request, result
                )
            return result
        except Exception as exc:
            result = {
                "success": False,
                "status": "uncertain",
                "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
            }
            self._finish_attempt(
                attempt, result=result, exception=exc
            )
            self._journal_failed_operation(
                "CANCEL_ORDER", request, result, exception=exc
            )
            return result

    async def cancel_orders(self, order_ids: list[str]) -> dict[str, Any]:
        if not self.config.real_submission_armed():
            return {
                "success": False,
                "status": "blocked",
                "failure_reason": "REAL_MANAGEMENT_NOT_ARMED",
            }
        request = {
            "purpose": "BATCH_CANCEL",
            "remote_order_ids": list(order_ids),
        }
        attempt = self._start_attempt("CANCEL_ORDERS", request)
        try:
            response = await (await self._client()).cancel_orders(
                order_ids=order_ids
            )
            payload = _dump(response)
            result = {
                "success": not bool(payload.get("not_canceled")),
                "status": (
                    "cancelled"
                    if not payload.get("not_canceled")
                    else "partial"
                ),
                **payload,
            }
            self._finish_attempt(attempt, result=result, response=payload)
            if not result.get("success"):
                self._journal_failed_operation(
                    "CANCEL_ORDERS", request, result
                )
            return result
        except Exception as exc:
            result = {
                "success": False,
                "status": "unknown",
                "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
            }
            self._finish_attempt(attempt, result=result, exception=exc)
            self._journal_failed_operation(
                "CANCEL_ORDERS", request, result, exception=exc
            )
            raise

    async def cancel_market_orders(
        self, condition_id: str, token_id: str | None = None
    ) -> dict[str, Any]:
        if not self.config.real_submission_armed():
            return {
                "success": False,
                "status": "blocked",
                "failure_reason": "REAL_MANAGEMENT_NOT_ARMED",
            }
        request = {
            "condition_id": condition_id,
            "token_id": token_id,
            "purpose": "MARKET_CANCEL",
        }
        attempt = self._start_attempt(
            "CANCEL_MARKET_ORDERS", request
        )
        try:
            response = await (await self._client()).cancel_market_orders(
                market=condition_id, token_id=token_id
            )
            payload = _dump(response)
            result = {
                "success": not bool(payload.get("not_canceled")),
                "status": (
                    "cancelled"
                    if not payload.get("not_canceled")
                    else "partial"
                ),
                **payload,
            }
            self._finish_attempt(attempt, result=result, response=payload)
            if not result.get("success"):
                self._journal_failed_operation(
                    "CANCEL_MARKET_ORDERS", request, result
                )
            return result
        except Exception as exc:
            result = {
                "success": False,
                "status": "unknown",
                "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
            }
            self._finish_attempt(attempt, result=result, exception=exc)
            self._journal_failed_operation(
                "CANCEL_MARKET_ORDERS", request, result, exception=exc
            )
            raise

    async def cancel_all_orders(self) -> dict[str, Any]:
        return {
            "success": False,
            "status": "blocked",
            "failure_reason": "GLOBAL_CANCEL_ALL_PROHIBITED",
        }

    async def heartbeat(self) -> dict[str, Any]:
        if not self.config.real_submission_armed():
            return {"success": False, "status": "disabled"}
        try:
            client = await self._client()
            # Unified SDK b21 has no public heartbeat wrapper. Its authenticated
            # transport signs this official endpoint with the owning credentials.
            payload = await client._ctx.secure_clob.post_json("/heartbeats", json=None)  # type: ignore[attr-defined]
            return {
                "success": isinstance(payload, dict) and payload.get("status") == "ok",
                "status": str(payload.get("status") if isinstance(payload, dict) else "unknown"),
            }
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
            }

    async def redeem(self, condition_id: str, *, authorized_intent: bool = False) -> dict[str, Any]:
        if not self.config.real_submission_armed() or not authorized_intent:
            return {"success": False, "status": "blocked", "failure_reason": "REDEMPTION_NOT_AUTHORIZED"}
        try:
            handle = await (await self._client()).redeem_positions(condition_id=condition_id)
            outcome = await handle.wait()
            payload = _dump(outcome)
            return {
                "success": True,
                "status": "confirmed",
                "transaction_hash": payload.get("transaction_hash"),
                "raw": sanitize(payload),
            }
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
            }

    @staticmethod
    def _normalize_response(response: Any) -> dict[str, Any]:
        payload = _dump(response)
        if payload.get("ok") is True:
            status = str(payload.get("status") or "unknown").lower()
            return {
                "success": True,
                "status": status,
                "polymarket_order_id": payload.get("order_id"),
                "making_amount": payload.get("making_amount"),
                "taking_amount": payload.get("taking_amount"),
                "trade_ids": payload.get("trade_ids") or [],
                "transaction_hashes": payload.get("transactions_hashes") or [],
                "fills": [],
            }
        return {
            "success": False,
            "status": "rejected",
            "failure_reason": payload.get("code") or "unknown",
            "message": payload.get("message") or "",
            "fills": [],
        }

    @staticmethod
    def _normalize_order(value: Any) -> dict[str, Any]:
        payload = _dump(value)
        return {
            "polymarket_order_id": payload.get("id"),
            "condition_id": payload.get("market"),
            "token_id": payload.get("token_id"),
            "side": str(payload.get("side") or "").lower(),
            "price": payload.get("price"),
            "size": payload.get("original_size"),
            "filled_size": payload.get("size_matched"),
            "status": str(payload.get("status") or "").lower(),
            "raw": sanitize(payload),
        }

    @staticmethod
    def _normalize_trade(value: Any) -> dict[str, Any]:
        payload = _dump(value)
        maker_orders = payload.get("maker_orders") or []
        order_id = payload.get("taker_order_id")
        fee_rate_bps = decimal_value(payload.get("fee_rate_bps"))
        price = decimal_value(payload.get("price"))
        size = decimal_value(payload.get("size"))
        # Only a positive bps on the trade message is authoritative here. A zero
        # (or missing) bps in a fee-enabled crypto market is not proof the fill
        # was free -- that fee is computed from a formula, not carried on the
        # trade. Leave those UNKNOWN and let reconciliation resolve them with
        # market fee context (see live/fee_accounting.py). This keeps the DB
        # from ever recording a false "0 / VERIFIED" for a fee-bearing taker.
        fee = (
            fee_amount(size, price, fee_rate_bps / Decimal("10000"))
            if fee_rate_bps is not None
            and fee_rate_bps > 0
            and price is not None
            and size is not None
            else None
        )
        return {
            "polymarket_trade_id": payload.get("id"),
            "polymarket_order_id": order_id,
            "condition_id": payload.get("market"),
            "token_id": payload.get("token_id"),
            "side": str(payload.get("side") or "").lower(),
            "price": payload.get("price"),
            "size": payload.get("size"),
            "fee": canonical_decimal(fee) if fee is not None else None,
            "fee_rate_bps": canonical_decimal(fee_rate_bps) if fee_rate_bps is not None else None,
            "fee_source": "polymarket_fee_rate_bps" if fee is not None else None,
            "fee_verification_status": "VERIFIED" if fee is not None else "UNKNOWN",
            "status": str(payload.get("status") or "matched").lower(),
            "matched_at": payload.get("matched_at"),
            "transaction_hash": payload.get("transaction_hash"),
            # Canonical account-trade metadata. These were only reachable by
            # re-parsing raw_message; promoting them costs nothing and keeps
            # liquidity role and fee provenance addressable.
            "liquidity_role": str(payload.get("trader_side") or "").upper() or None,
            "maker_address": payload.get("maker_address"),
            "owner": payload.get("owner"),
            "outcome": payload.get("outcome"),
            "bucket_index": payload.get("bucket_index"),
            "last_update_at": payload.get("updated_at"),
            "maker_order_ids": [
                item.get("order_id") for item in maker_orders if isinstance(item, dict)
            ],
            "raw_message": sanitize(payload),
        }

    @staticmethod
    def _normalize_position(value: Any) -> dict[str, Any]:
        payload = _dump(value)
        return {
            "condition_id": payload.get("condition_id"),
            "token_id": payload.get("token_id"),
            "outcome": payload.get("outcome"),
            "size": payload.get("size") or "0",
            "average_price": payload.get("avg_price"),
            "redeemable": payload.get("redeemable"),
            "current_value": payload.get("current_value"),
            "orphan": _d(payload.get("size")) > 0,
            "raw": sanitize(payload),
        }
