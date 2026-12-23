"""BTC/USD reference price feed (Chainlink via Polymarket PolyBolt; RTDS legacy).

The feed runs as its own asyncio task. Per tick it only parses the message
and updates in-memory state; it never touches the database. Every read API
(``current``, ``open_price``, ``close_price``, ``price_at``) is a pure
in-memory lookup that is safe to call from the entry hot path.

Window boundaries follow the market slug ``btc-updown-5m-<start_epoch>``:
the window open price is the first tick whose payload timestamp is
``>= window_start`` and the close price is the first tick ``>= window_end``
(``window_start + 300``). One boundary map serves both: the close of one
window is the open of the next.

The same connection also carries Chainlink's 60-second TWAP stream (the
market's resolution source), kept in a separate state. Polymarket's
"price to beat" is the TWAP value at the window start (verified against
Gamma ``eventMetadata.priceToBeat``), so the gate and the deal snapshots
measure the spot price against ``reference_open`` (the TWAP open), never
against the spot open.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import random
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

WINDOW_SECONDS = 300
WINDOW_MS = WINDOW_SECONDS * 1000
EXPECTED_TICK_INTERVAL_MS = 1000
# A tick arriving more than 1.5 intervals after the previous one marks a gap.
GAP_THRESHOLD_MS = 1500
BUFFER_RETENTION_MS = 15 * 60 * 1000
BOUNDARY_RETENTION_MS = 24 * 60 * 60 * 1000
WINDOW_STATS_RETENTION = 288

RTDS_URL = "wss://ws-live-data.polymarket.com"
RTDS_TOPIC = "crypto_prices_chainlink"
RTDS_TWAP_TOPIC = "crypto_prices_twap_sixty"
# The spot snapshot arrives as topic "crypto_prices"; the TWAP snapshot keeps
# its own topic and carries ``window_s`` in the payload.
RTDS_SPOT_SNAPSHOT_TOPIC = "crypto_prices"
RTDS_SYMBOL = "btc/usd"
RTDS_PING_INTERVAL_SECONDS = 5.0
# full_accuracy_value is an integer scaled by 1e18 (Chainlink Data Streams).
FULL_ACCURACY_SCALE = Decimal(10) ** 18
FULL_ACCURACY_TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class BtcTick:
    price: Decimal
    ts_ms: int
    received_ms: int


def window_start_from_event_id(event_id: str) -> int | None:
    """Window start epoch (seconds) from ``btc-updown-5m-<start>``."""
    try:
        return int(str(event_id).rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return None


def side_outcome_map(market: dict[str, Any]) -> dict[str, str] | None:
    """{"YES": "UP"|"DOWN", "NO": ...} from the market's Gamma outcome labels.

    Discovery stores the labels in ``raw_market_info``. Returns None when they
    are missing or are not exactly one Up and one Down; callers fail closed.
    """
    info = market.get("raw_market_info")
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except ValueError:
            return None
    if not isinstance(info, dict):
        return None
    yes = str(info.get("yes_outcome_label") or "").strip().upper()
    no = str(info.get("no_outcome_label") or "").strip().upper()
    if {yes, no} != {"UP", "DOWN"}:
        return None
    return {"YES": yes, "NO": no}


def rtds_subscribe_message() -> str:
    # RTDS compares the ``filters`` string literally. ``{"symbol": "btc/usd"}``
    # (with a space) is accepted silently and yields one snapshot followed by
    # no updates at all, so both levels must be serialized compactly.
    filters = json.dumps({"symbol": RTDS_SYMBOL}, separators=(",", ":"))
    return json.dumps(
        {
            "action": "subscribe",
            "subscriptions": [
                {"topic": RTDS_TOPIC, "type": "*", "filters": filters},
                {"topic": RTDS_TWAP_TOPIC, "type": "*", "filters": filters},
            ],
        },
        separators=(",", ":"),
    )


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def _tick_price(payload: dict[str, Any]) -> tuple[Decimal | None, bool]:
    """Price from full_accuracy_value when consistent, else from value.

    Returns ``(price, precision_mismatch)``.
    """
    value = _decimal(payload.get("value"))
    full = payload.get("full_accuracy_value")
    if full in (None, ""):
        return value, False
    try:
        scaled = Decimal(str(full)) / FULL_ACCURACY_SCALE
    except (InvalidOperation, ValueError):
        return value, True
    if not scaled.is_finite() or scaled <= 0:
        return value, True
    if value is not None and abs(scaled - value) > FULL_ACCURACY_TOLERANCE:
        return value, True
    return scaled, False


def parse_rtds_message(raw: Any) -> dict[str, Any]:
    """Parse one RTDS frame.

    Returns ``{"kind": "update"|"snapshot"|"ignore", "stream": "spot"|"twap",
    "ticks": [(ts_ms, price)], "precision_mismatch": int}``. Floats are parsed
    as Decimal so the snapshot's float ``value`` keeps its printed digits.
    """
    result: dict[str, Any] = {
        "kind": "ignore", "stream": "spot", "ticks": [], "precision_mismatch": 0,
    }
    if not raw or not isinstance(raw, (str, bytes)):
        return result
    try:
        message = json.loads(raw, parse_float=Decimal)
    except ValueError:
        return result
    if not isinstance(message, dict):
        return result
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return result
    symbol = str(payload.get("symbol") or "").lower()
    if symbol and symbol != RTDS_SYMBOL:
        return result
    topic = message.get("topic")
    if topic == RTDS_TWAP_TOPIC or "window_s" in payload:
        stream = "twap"
    elif topic in (RTDS_TOPIC, RTDS_SPOT_SNAPSHOT_TOPIC):
        stream = "spot"
    else:
        return result
    result["stream"] = stream
    if isinstance(payload.get("data"), list):
        ticks = []
        mismatches = 0
        for item in payload["data"]:
            if not isinstance(item, dict):
                continue
            price, mismatch = _tick_price(item)
            ts = item.get("timestamp")
            if price is None or not isinstance(ts, int):
                continue
            mismatches += int(mismatch)
            ticks.append((ts, price))
        result.update(kind="snapshot", ticks=ticks, precision_mismatch=mismatches)
        return result
    if topic not in (RTDS_TOPIC, RTDS_TWAP_TOPIC):
        return result
    ts = payload.get("timestamp")
    price, mismatch = _tick_price(payload)
    if price is None or not isinstance(ts, int):
        return result
    result.update(kind="update", ticks=[(ts, price)], precision_mismatch=int(mismatch))
    return result


class BtcReferenceState:
    """In-memory tick store. No I/O; every method is O(log n) or O(1)."""

    def __init__(
        self,
        *,
        open_tick_max_offset_ms: int = 2000,
        clock_ms: Callable[[], int] | None = None,
    ):
        self.open_tick_max_offset_ms = int(open_tick_max_offset_ms)
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._ticks: list[BtcTick] = []
        self._keys: list[int] = []
        self._latest: BtcTick | None = None
        self._last_live_ts: int | None = None
        self._boundaries: dict[int, BtcTick] = {}
        self._window_stats: dict[int, dict[str, int]] = {}
        self.expected_interval_ms = EXPECTED_TICK_INTERVAL_MS
        self.gap_threshold_ms = GAP_THRESHOLD_MS
        self.ticks_total = 0
        self.duplicates = 0
        self.out_of_order = 0
        self.backfilled = 0
        self.gaps = 0
        self.missing_ticks = 0
        self.precision_mismatches = 0

    # ------------------------------------------------------------- ingest
    def ingest(self, ts_ms: int, price: Decimal, *, received_ms: int | None = None,
               from_snapshot: bool = False) -> bool:
        received = int(received_ms if received_ms is not None else self._clock_ms())
        ts_ms = int(ts_ms)
        index = bisect.bisect_left(self._keys, ts_ms)
        if index < len(self._keys) and self._keys[index] == ts_ms:
            if not from_snapshot:
                self.duplicates += 1
            return False
        if self._keys and ts_ms < self._keys[0] and (
            self._keys[-1] - ts_ms > BUFFER_RETENTION_MS
        ):
            return False
        tick = BtcTick(price=price, ts_ms=ts_ms, received_ms=received)
        if from_snapshot:
            self.backfilled += 1
        elif self._last_live_ts is not None and ts_ms < self._last_live_ts:
            self.out_of_order += 1
        elif self._last_live_ts is not None:
            step = ts_ms - self._last_live_ts
            if step > self.gap_threshold_ms:
                self.gaps += 1
                self.missing_ticks += max(1, round(step / self.expected_interval_ms) - 1)
                self._window_stat(ts_ms // 1000)["gaps"] += 1
        if not from_snapshot:
            self.ticks_total += 1
            if self._last_live_ts is None or ts_ms > self._last_live_ts:
                self._last_live_ts = ts_ms
        self._keys.insert(index, ts_ms)
        self._ticks.insert(index, tick)
        if self._latest is None or ts_ms > self._latest.ts_ms:
            self._latest = tick
        self._note_boundary(tick)
        self._trim()
        return True

    def note_stall(self, at_ms: int | None = None) -> None:
        moment = int(at_ms if at_ms is not None else self._clock_ms())
        self._window_stat(moment // 1000)["stalls"] += 1

    def _window_stat(self, epoch_seconds: int) -> dict[str, int]:
        start = epoch_seconds // WINDOW_SECONDS * WINDOW_SECONDS
        stats = self._window_stats.get(start)
        if stats is None:
            stats = self._window_stats[start] = {"gaps": 0, "stalls": 0}
            if len(self._window_stats) > WINDOW_STATS_RETENTION:
                del self._window_stats[min(self._window_stats)]
        return stats

    def _note_boundary(self, tick: BtcTick) -> None:
        boundary_ms = tick.ts_ms // WINDOW_MS * WINDOW_MS
        current = self._boundaries.get(boundary_ms)
        if current is None or tick.ts_ms < current.ts_ms:
            self._boundaries[boundary_ms] = tick

    def _trim(self) -> None:
        newest = self._keys[-1]
        cutoff = bisect.bisect_left(self._keys, newest - BUFFER_RETENTION_MS)
        if cutoff:
            del self._keys[:cutoff]
            del self._ticks[:cutoff]
        if len(self._boundaries) > WINDOW_STATS_RETENTION + 4:
            floor = newest - BOUNDARY_RETENTION_MS
            for key in [key for key in self._boundaries if key < floor]:
                del self._boundaries[key]

    # -------------------------------------------------------------- reads
    def current(self) -> BtcTick | None:
        return self._latest

    def boundary_status(self, boundary_epoch_seconds: int) -> tuple[BtcTick | None, str]:
        """First tick at/after a 5-minute boundary, with OK/NO_TICK/TICK_TOO_LATE."""
        boundary_ms = int(boundary_epoch_seconds) * 1000
        tick = self._boundaries.get(boundary_ms)
        if tick is None:
            return None, "NO_TICK"
        if tick.ts_ms - boundary_ms > self.open_tick_max_offset_ms:
            return None, "TICK_TOO_LATE"
        return tick, "OK"

    def open_price(self, window_start: int) -> BtcTick | None:
        return self.boundary_status(window_start)[0]

    def close_price(self, window_end: int) -> BtcTick | None:
        return self.boundary_status(window_end)[0]

    def price_at(self, ts_ms: int) -> BtcTick | None:
        """Newest buffered tick with payload timestamp <= ts_ms."""
        index = bisect.bisect_right(self._keys, int(ts_ms)) - 1
        if index < 0:
            return None
        return self._ticks[index]

    def ticks_between(self, start_ms: int, end_ms: int) -> list[BtcTick]:
        """Buffered ticks with payload timestamp in [start_ms, end_ms]."""
        lo = bisect.bisect_left(self._keys, int(start_ms))
        hi = bisect.bisect_right(self._keys, int(end_ms))
        return list(self._ticks[lo:hi])

    def window_stats(self, window_start: int) -> dict[str, int]:
        stats = self._window_stats.get(int(window_start)) or {}
        return {"gaps": int(stats.get("gaps", 0)), "stalls": int(stats.get("stalls", 0))}

    def boundary_windows(self) -> list[int]:
        return sorted(key // 1000 for key in self._boundaries)

    def buffer_size(self) -> int:
        return len(self._ticks)


class BtcReferenceProvider:
    """Interface for a BTC reference feed. Reads never perform I/O."""

    name = "base"

    def __init__(self, *, open_tick_max_offset_ms: int = 2000,
                 clock_ms: Callable[[], int] | None = None):
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.state = BtcReferenceState(
            open_tick_max_offset_ms=open_tick_max_offset_ms, clock_ms=self._clock_ms,
        )
        # Chainlink 60s TWAP (resolution source). Its window-start value is
        # the market's price to beat (see reference_open).
        self.twap_state = BtcReferenceState(
            open_tick_max_offset_ms=open_tick_max_offset_ms, clock_ms=self._clock_ms,
        )
        self.connected = False
        self.reconnects = 0
        self.stalls = 0
        self.last_error = ""
        self.running = False

    def now_ms(self) -> int:
        return int(self._clock_ms())

    async def run(self, stop: asyncio.Event) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def current(self) -> BtcTick | None:
        return self.state.current()

    def open_price(self, window_start: int) -> BtcTick | None:
        return self.state.open_price(window_start)

    def close_price(self, window_end: int) -> BtcTick | None:
        return self.state.close_price(window_end)

    def price_at(self, ts_ms: int) -> BtcTick | None:
        return self.state.price_at(ts_ms)

    def ticks_between(self, start_ms: int, end_ms: int) -> list[BtcTick]:
        return self.state.ticks_between(start_ms, end_ms)

    def twap_current(self) -> BtcTick | None:
        return self.twap_state.current()

    def twap_price_at(self, ts_ms: int) -> BtcTick | None:
        return self.twap_state.price_at(ts_ms)

    def twap_boundary(self, boundary_epoch_seconds: int) -> BtcTick | None:
        return self.twap_state.boundary_status(boundary_epoch_seconds)[0]

    def reference_open(self, window_start: int) -> BtcTick | None:
        """The market's price to beat: the TWAP tick at the window start.

        The spot open can differ from it by tens of dollars (median ~$12,
        p90 ~$44 on live data), enough to flip the side. None when the TWAP
        boundary tick is missing; callers fail closed.
        """
        return self.twap_boundary(window_start)

    def health(self) -> dict[str, Any]:
        now = self.now_ms()
        latest = self.state.current()
        twap = self.twap_state.current()
        return {
            "provider": self.name,
            "running": self.running,
            "connected": self.connected,
            "last_tick_age_ms": (now - latest.received_ms) if latest else None,
            "last_payload_age_ms": (now - latest.ts_ms) if latest else None,
            "reconnects": self.reconnects,
            "stalls": self.stalls,
            "gaps": self.state.gaps,
            "missing_ticks": self.state.missing_ticks,
            "ticks_total": self.state.ticks_total,
            "duplicates": self.state.duplicates,
            "out_of_order": self.state.out_of_order,
            "backfilled": self.state.backfilled,
            "precision_mismatches": self.state.precision_mismatches,
            "buffer_size": self.state.buffer_size(),
            "twap_ticks_total": self.twap_state.ticks_total,
            "twap_last_payload_age_ms": (now - twap.ts_ms) if twap else None,
            "twap_gaps": self.twap_state.gaps,
            "last_error": self.last_error,
        }


class RtdsChainlinkProvider(BtcReferenceProvider):
    """Public Polymarket RTDS, topics crypto_prices_chainlink (spot) and
    crypto_prices_twap_sixty (60s TWAP), btc/usd. No credentials."""

    name = "rtds"

    def __init__(
        self,
        *,
        url: str = RTDS_URL,
        stall_seconds: float = 10.0,
        open_tick_max_offset_ms: int = 2000,
        ping_interval_seconds: float = RTDS_PING_INTERVAL_SECONDS,
        connect: Callable[..., Any] | None = None,
        clock_ms: Callable[[], int] | None = None,
        max_backoff_seconds: float = 30.0,
        logger: logging.Logger | None = None,
    ):
        super().__init__(open_tick_max_offset_ms=open_tick_max_offset_ms, clock_ms=clock_ms)
        self.url = url
        self.stall_seconds = float(stall_seconds)
        self.ping_interval_seconds = float(ping_interval_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._connect = connect
        self._logger = logger or logging.getLogger(__name__)

    def _open(self) -> Any:
        if self._connect is not None:
            return self._connect(self.url)
        import websockets

        return websockets.connect(
            self.url, open_timeout=10, close_timeout=2,
            ping_interval=None, max_size=2 ** 20,
        )

    def handle_raw(self, raw: Any) -> int:
        """Apply one frame to state. Returns the number of new live spot ticks.

        Only spot ticks count as progress for the stall watchdog: the gate
        depends on spot, and a silent spot stream must reconnect even while
        TWAP frames keep arriving.
        """
        parsed = parse_rtds_message(raw)
        if parsed["kind"] == "ignore":
            return 0
        received = self.now_ms()
        twap = parsed["stream"] == "twap"
        state = self.twap_state if twap else self.state
        state.precision_mismatches += parsed["precision_mismatch"]
        snapshot = parsed["kind"] == "snapshot"
        added = 0
        for ts_ms, price in parsed["ticks"]:
            if state.ingest(ts_ms, price, received_ms=received, from_snapshot=snapshot):
                added += 0 if snapshot or twap else 1
        return added

    async def _session(self, stop: asyncio.Event) -> bool:
        """One connection. Returns True when at least one live tick arrived."""
        got_tick = False
        async with self._open() as ws:
            self.connected = True
            await ws.send(rtds_subscribe_message())
            last_progress = time.monotonic()
            last_ping = last_progress
            while not stop.is_set():
                now = time.monotonic()
                if now - last_ping >= self.ping_interval_seconds:
                    await ws.send("PING")
                    last_ping = now
                if now - last_progress > self.stall_seconds:
                    self.stalls += 1
                    self.state.note_stall()
                    self.last_error = "STALL"
                    self._logger.warning(
                        "BTC_FEED_STALL provider=%s silent_s=%.1f", self.name, now - last_progress,
                    )
                    return got_tick
                timeout = max(
                    0.05,
                    min(
                        self.ping_interval_seconds - (now - last_ping),
                        self.stall_seconds - (now - last_progress),
                        1.0,
                    ),
                )
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout)
                except asyncio.TimeoutError:
                    continue
                if raw == "PONG":
                    continue
                if self.handle_raw(raw):
                    got_tick = True
                    last_progress = time.monotonic()
        return got_tick

    async def run(self, stop: asyncio.Event) -> None:
        self.running = True
        attempt = 0
        try:
            while not stop.is_set():
                try:
                    if await self._session(stop):
                        attempt = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                    self._logger.warning("BTC_FEED_ERROR provider=%s %s", self.name, self.last_error)
                finally:
                    self.connected = False
                if stop.is_set():
                    break
                delay = min(self.max_backoff_seconds, 2 ** min(attempt, 5)) * random.uniform(0.5, 1.0)
                attempt += 1
                self.reconnects += 1
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.running = False
            self.connected = False


POLYBOLT_URL = "wss://ws-live-v2.polymarket.com/ws"
POLYBOLT_SPOT_CHANNEL = "price.crypto"
POLYBOLT_TWAP_CHANNEL = "price.crypto.twap"
POLYBOLT_SYMBOL = "btcusd"
POLYBOLT_PROVIDER = "chainlink"
POLYBOLT_AUTH_TIMEOUT_SECONDS = 10.0
# PolyBolt sends full_accuracy_value as an exact decimal string (no 1e18
# scaling); it must agree with the float ``value`` to the cent.
POLYBOLT_VALUE_TOLERANCE = Decimal("0.01")


def polybolt_subscribe_message() -> str:
    """Chainlink BTC/USD spot and 60 s TWAP (the resolution source)."""
    return json.dumps(
        {
            "op": "subscribe",
            "rid": "s1",
            "subscriptions": [
                {
                    "channel": POLYBOLT_SPOT_CHANNEL,
                    "filter": {"symbol": POLYBOLT_SYMBOL, "provider": POLYBOLT_PROVIDER},
                },
                {
                    "channel": POLYBOLT_TWAP_CHANNEL,
                    "filter": {
                        "symbol": POLYBOLT_SYMBOL,
                        "window_seconds": 60,
                        "provider": POLYBOLT_PROVIDER,
                    },
                },
            ],
        },
        separators=(",", ":"),
    )


def polybolt_auth_message(credentials: dict[str, str]) -> str:
    frame: dict[str, Any] = {
        "op": "auth",
        "rid": "a1",
        "auth": {
            "apiKey": credentials["apiKey"],
            "secret": credentials["secret"],
            "passphrase": credentials["passphrase"],
        },
    }
    if credentials.get("chainlink_api_key"):
        frame["chainlink_api_key"] = credentials["chainlink_api_key"]
    return json.dumps(frame, separators=(",", ":"))


def _polybolt_price(item: dict[str, Any]) -> tuple[Decimal | None, bool]:
    value = _decimal(item.get("value"))
    full = item.get("full_accuracy_value")
    if full in (None, ""):
        return value, False
    exact = _decimal(full)
    if exact is None:
        return value, True
    if value is not None and abs(exact - value) > POLYBOLT_VALUE_TOLERANCE:
        return value, True
    return exact, False


def parse_polybolt_message(raw: Any) -> dict[str, Any]:
    """Parse one PolyBolt frame into the same shape as parse_rtds_message.

    Control frames (authed/subscribed/error/pong) come back as
    ``kind="control"`` with ``op`` and ``code``.
    """
    result: dict[str, Any] = {
        "kind": "ignore", "stream": "spot", "ticks": [], "precision_mismatch": 0,
    }
    if not raw or not isinstance(raw, (str, bytes)):
        return result
    try:
        message = json.loads(raw, parse_float=Decimal)
    except ValueError:
        return result
    if not isinstance(message, dict):
        return result
    if message.get("op"):
        result.update(
            kind="control", op=str(message.get("op")),
            code=str(message.get("code") or ""), channel=str(message.get("channel") or ""),
            provider=str(message.get("provider") or ""),
        )
        return result
    channel = message.get("channel")
    if channel == POLYBOLT_TWAP_CHANNEL:
        stream = "twap"
    elif channel == POLYBOLT_SPOT_CHANNEL:
        stream = "spot"
    else:
        return result
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return result
    symbol = str(payload.get("symbol") or "").lower()
    if symbol and symbol != POLYBOLT_SYMBOL:
        return result
    source = str(payload.get("source") or "").lower()
    if source and source != POLYBOLT_PROVIDER:
        # A provider fallback (pyth/binance) is not the resolution source.
        return result
    result["stream"] = stream
    if message.get("snapshot") is True or isinstance(payload.get("data"), list):
        ticks = []
        mismatches = 0
        for item in payload.get("data") or []:
            if not isinstance(item, dict):
                continue
            price, mismatch = _polybolt_price(item)
            ts = item.get("timestamp")
            if price is None or not isinstance(ts, int):
                continue
            mismatches += int(mismatch)
            ticks.append((ts, price))
        result.update(kind="snapshot", ticks=ticks, precision_mismatch=mismatches)
        return result
    price, mismatch = _polybolt_price(payload)
    ts = payload.get("timestamp")
    if price is None or not isinstance(ts, int):
        return result
    result.update(kind="update", ticks=[(ts, price)], precision_mismatch=int(mismatch))
    return result


def env_polybolt_credentials() -> dict[str, str] | None:
    """The trader's own CLOB API credentials (+ optional Chainlink key)."""
    import os

    values = {
        "apiKey": (os.getenv("POLYMARKET_API_KEY") or "").strip(),
        "secret": (os.getenv("POLYMARKET_API_SECRET") or "").strip(),
        "passphrase": (os.getenv("POLYMARKET_API_PASSPHRASE") or "").strip(),
    }
    if not all(values.values()):
        return None
    chainlink = (os.getenv("POLYBOLT_CHAINLINK_API_KEY") or "").strip()
    if chainlink:
        values["chainlink_api_key"] = chainlink
    return values


class PolyBoltError(RuntimeError):
    pass


class PolyBoltProvider(RtdsChainlinkProvider):
    """Polymarket PolyBolt (replaced RTDS price topics on 2026-11-30).

    Channels price.crypto and price.crypto.twap (60 s), btcusd, provider
    pinned to chainlink. Requires the trader's CLOB API credentials; the
    server pings every 25 s and the websockets library answers. Reconnect,
    backoff and the spot stall watchdog are inherited from the RTDS provider.
    """

    name = "polybolt"

    def __init__(
        self,
        *,
        url: str = POLYBOLT_URL,
        credentials: Callable[[], dict[str, str] | None] | None = None,
        **kwargs: Any,
    ):
        super().__init__(url=url, **kwargs)
        self._credentials = credentials or env_polybolt_credentials
        self.provider_ack: dict[str, str] = {}

    def _open(self) -> Any:
        if self._connect is not None:
            return self._connect(self.url)
        import websockets

        return websockets.connect(
            self.url, open_timeout=10, close_timeout=2, max_size=2 ** 20,
        )

    def handle_raw(self, raw: Any) -> int:
        parsed = parse_polybolt_message(raw)
        if parsed["kind"] in ("ignore", "control"):
            return 0
        received = self.now_ms()
        twap = parsed["stream"] == "twap"
        state = self.twap_state if twap else self.state
        state.precision_mismatches += parsed["precision_mismatch"]
        snapshot = parsed["kind"] == "snapshot"
        added = 0
        for ts_ms, price in parsed["ticks"]:
            if state.ingest(ts_ms, price, received_ms=received, from_snapshot=snapshot):
                added += 0 if snapshot or twap else 1
        return added

    async def _authenticate(self, ws: Any) -> None:
        credentials = self._credentials()
        if not credentials:
            raise PolyBoltError("CREDENTIALS_MISSING")
        await ws.send(polybolt_auth_message(credentials))
        deadline = time.monotonic() + POLYBOLT_AUTH_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PolyBoltError("AUTH_TIMEOUT")
            raw = await asyncio.wait_for(ws.recv(), remaining)
            parsed = parse_polybolt_message(raw)
            if parsed["kind"] != "control":
                continue
            if parsed["op"] == "authed":
                return
            if parsed["op"] == "error":
                raise PolyBoltError(f"AUTH_{parsed['code'] or 'ERROR'}")

    async def _session(self, stop: asyncio.Event) -> bool:
        got_tick = False
        async with self._open() as ws:
            await self._authenticate(ws)
            self.connected = True
            await ws.send(polybolt_subscribe_message())
            last_progress = time.monotonic()
            while not stop.is_set():
                now = time.monotonic()
                if now - last_progress > self.stall_seconds:
                    self.stalls += 1
                    self.state.note_stall()
                    self.last_error = "STALL"
                    self._logger.warning(
                        "BTC_FEED_STALL provider=%s silent_s=%.1f", self.name, now - last_progress,
                    )
                    return got_tick
                timeout = max(0.05, min(self.stall_seconds - (now - last_progress), 1.0))
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout)
                except asyncio.TimeoutError:
                    continue
                parsed = parse_polybolt_message(raw)
                if parsed["kind"] == "control":
                    if parsed["op"] == "subscribed":
                        self.provider_ack[parsed["channel"]] = parsed["provider"]
                    elif parsed["op"] == "error":
                        # Subscription refused (bad filter, provider, key):
                        # surface it and reconnect with backoff.
                        raise PolyBoltError(
                            f"{parsed['channel'] or 'frame'}:{parsed['code'] or 'ERROR'}"
                        )
                    continue
                if self.handle_raw(raw):
                    got_tick = True
                    last_progress = time.monotonic()
        return got_tick


CANDLESTICK_URL = "https://priceapi.dataengine.chain.link"
CANDLESTICK_SYMBOL = "BTCUSD"
CANDLESTICK_USER_AGENT = "data-streams-client/1.0"
CANDLESTICK_TOKEN_MARGIN_SECONDS = 600
CANDLESTICK_EXPECTED_INTERVAL_MS = 2000
# Ticks come every ~2 s (max 4 s seen). A longer hole makes the 60 s average
# unreliable, so no TWAP is produced for it and the gate fails closed.
CANDLESTICK_MAX_GAP_MS = 6000
TWAP_WINDOW_MS = 60_000
# The stream's timestamps run ~1 s behind the official TWAP samples: averaging
# [T-61 s, T-1 s] matched priceToBeat within $0.38 on 13/13 windows
# (2026-12-23), against $1.34 without the shift.
CANDLESTICK_TWAP_SHIFT_MS = 1000


def env_candlestick_credentials() -> dict[str, str] | None:
    """Chainlink Data Streams user name + CandleStick API key."""
    import os

    values = {
        "login": (os.getenv("CHAINLINK_CANDLESTICK_USER") or "").strip(),
        "password": (os.getenv("CHAINLINK_CANDLESTICK_API_KEY") or "").strip(),
    }
    return values if all(values.values()) else None


def parse_candlestick_line(raw: Any) -> tuple[int, Decimal] | None:
    """(ts_ms, price) from one streaming trade line; None for anything else."""
    try:
        message = json.loads(raw, parse_float=Decimal)
    except (TypeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get("f") != "t":
        return None
    if message.get("i") != CANDLESTICK_SYMBOL:
        return None
    price, ts = _decimal(message.get("p")), message.get("t")
    if price is None or not price.is_finite() or price <= 0:
        return None
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return None
    return ts * 1000, price / FULL_ACCURACY_SCALE


class CandlestickError(RuntimeError):
    pass


class CandlestickProvider(RtdsChainlinkProvider):
    """Chainlink CandleStick API: same BTC/USD feed as the market, over HTTPS.

    Added 2026-12-23 because PolyBolt refuses the Chainlink provider
    (``chainlink_not_entitled``). It streams spot only, so the 60 s TWAP (the
    price to beat) is computed here from the spot ticks. After a (re)connect
    the TWAP needs 61 s of continuous ticks before a window start; without
    them that window has no open price and the gate blocks its entries.
    """

    name = "candlestick"

    def __init__(
        self,
        *,
        url: str = CANDLESTICK_URL,
        credentials: Callable[[], dict[str, str] | None] | None = None,
        transport: Any = None,
        **kwargs: Any,
    ):
        super().__init__(url=url, **kwargs)
        self._credentials = credentials or env_candlestick_credentials
        self._transport = transport
        self._token = ""
        self._token_expires = 0.0
        for state in (self.state, self.twap_state):
            state.expected_interval_ms = CANDLESTICK_EXPECTED_INTERVAL_MS
            state.gap_threshold_ms = CANDLESTICK_MAX_GAP_MS

    def _twap_at(self, at_ms: int) -> Decimal | None:
        """Time-weighted spot average of the 60 s ending at ``at_ms`` - shift."""
        end = at_ms - CANDLESTICK_TWAP_SHIFT_MS
        start = end - TWAP_WINDOW_MS
        first = self.state.price_at(start)
        if first is None:
            return None
        ticks = [first, *self.state.ticks_between(start + 1, end)]
        edges = [tick.ts_ms for tick in ticks] + [end]
        if any(b - a > CANDLESTICK_MAX_GAP_MS for a, b in zip(edges, edges[1:])):
            return None
        total = Decimal(0)
        for tick, upto in zip(ticks, edges[1:]):
            total += tick.price * (upto - max(tick.ts_ms, start))
        return (total / TWAP_WINDOW_MS).quantize(Decimal("0.00000001"))

    def handle_raw(self, raw: Any) -> int:
        parsed = parse_candlestick_line(raw)
        if parsed is None:
            return 0
        ts_ms, price = parsed
        received = self.now_ms()
        previous = self.state.current()
        if not self.state.ingest(ts_ms, price, received_ms=received):
            return 0
        if previous is not None and ts_ms < previous.ts_ms:
            return 1
        boundary = ts_ms // WINDOW_MS * WINDOW_MS
        moments = [ts_ms]
        if previous is not None and previous.ts_ms < boundary < ts_ms:
            # The price to beat is the average exactly at the window start.
            moments.insert(0, boundary)
        for moment in moments:
            average = self._twap_at(moment)
            if average is not None:
                self.twap_state.ingest(moment, average, received_ms=received)
        return 1

    async def _authorize(self, client: Any) -> str:
        if self._token and time.time() < self._token_expires - CANDLESTICK_TOKEN_MARGIN_SECONDS:
            return self._token
        credentials = self._credentials()
        if not credentials:
            raise CandlestickError("CREDENTIALS_MISSING")
        response = await client.post("/api/v1/authorize", data=credentials)
        if response.status_code != 200:
            raise CandlestickError(f"AUTH_HTTP_{response.status_code}")
        try:
            data = response.json()["d"]
            self._token, self._token_expires = str(data["access_token"]), float(data["expiration"])
        except (KeyError, TypeError, ValueError):
            self._token = ""
        if not self._token:
            raise CandlestickError("AUTH_BAD_RESPONSE")
        return self._token

    async def _session(self, stop: asyncio.Event) -> bool:
        import httpx

        got_tick = False
        last_progress = time.monotonic()
        try:
            async with httpx.AsyncClient(
                base_url=self.url, transport=self._transport,
                headers={"User-Agent": CANDLESTICK_USER_AGENT},
                timeout=httpx.Timeout(10.0, read=self.stall_seconds),
            ) as client:
                token = await self._authorize(client)
                async with client.stream(
                    "GET", "/api/v1/streaming", params={"symbol": CANDLESTICK_SYMBOL},
                    headers={"Authorization": f"Bearer {token}"},
                ) as response:
                    if response.status_code != 200:
                        if response.status_code in (401, 403):
                            self._token = ""
                        raise CandlestickError(f"STREAM_HTTP_{response.status_code}")
                    self.connected = True
                    last_progress = time.monotonic()
                    async for line in response.aiter_lines():
                        if stop.is_set():
                            return got_tick
                        if self.handle_raw(line):
                            got_tick = True
                            last_progress = time.monotonic()
                        elif time.monotonic() - last_progress > self.stall_seconds:
                            # Heartbeats only: the price itself went silent.
                            self._note_silence(last_progress)
                            return got_tick
            self.last_error = "STREAM_CLOSED"
        except httpx.ReadTimeout:
            self._note_silence(last_progress)
            return got_tick
        except httpx.TransportError as exc:
            if not got_tick:
                raise
            self.last_error = type(exc).__name__
        # Dropped after a healthy run: reconnect without growing the backoff.
        self._logger.warning("BTC_FEED_DISCONNECTED provider=%s %s", self.name, self.last_error)
        return got_tick

    def _note_silence(self, last_progress: float) -> None:
        self.stalls += 1
        self.state.note_stall()
        self.last_error = "STALL"
        self._logger.warning(
            "BTC_FEED_STALL provider=%s silent_s=%.1f", self.name, time.monotonic() - last_progress,
        )


def build_btc_reference_provider(config: Any) -> BtcReferenceProvider:
    provider = str(getattr(config, "btc_feed_provider", "polybolt") or "polybolt").lower()
    offset = int(getattr(config, "btc_open_tick_max_offset_ms", 2000))
    if provider in ("polybolt", "candlestick"):
        cls = PolyBoltProvider if provider == "polybolt" else CandlestickProvider
        return cls(
            stall_seconds=float(getattr(config, "btc_feed_stall_seconds", 10)),
            open_tick_max_offset_ms=offset,
        )
    return RtdsChainlinkProvider(
        stall_seconds=float(getattr(config, "btc_feed_stall_seconds", 10)),
        open_tick_max_offset_ms=offset,
    )
