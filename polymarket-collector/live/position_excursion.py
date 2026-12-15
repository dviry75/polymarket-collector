"""How far each position went against us: measurement only (2026-12-15).

For every position, from its entry until its 5-minute market closes:

* ``min_bid`` — the lowest best bid of the token we hold (what selling could
  get at the top of the book);
* ``worst_sell5`` — while BTC was on the wrong side of the price to beat, the
  worst VWAP of selling 5 shares into the bid ladder (what the STOP would
  have received);
* ``btc_extreme`` — BTC's furthest point against our side, in $ from the
  price to beat (positive when it never went against us: its closest point).

None of this gates, delays or touches an order. It never runs on the BUY
path: a dedicated low-priority asyncio task wakes every 0.5 s, reads only
what the trader already holds in RAM (hot-state positions, the market-WS
book, the BTC feed buffer), keeps one small record per position, and writes
ONE audit-timeline row per position (reason_code POSITION_EXCURSION) after
the market closes, in a worker thread. Every error is swallowed into
``last_error``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import logging
import time
from typing import Any, Callable, Iterable

from .book_walk import book_walk_detail
from .btc_reference_recorder import directional
from .btc_reference_feed import window_start_from_event_id
from .order_book import decimal_value

SAMPLE_INTERVAL_SECONDS = 0.5
SELL_SIZE = Decimal("5")
WINDOW_SECONDS = 300
# Finalize a little after the close so the last BTC ticks are buffered.
FINALIZE_GRACE_MS = 3000
REASON_CODE = "POSITION_EXCURSION"
_MAX_TRACKED = 16


def _iso_ms(value: Any) -> int | None:
    try:
        return int(
            datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
            * 1000
        )
    except (TypeError, ValueError):
        return None


def _iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _text(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


@dataclass
class _Track:
    position_id: str
    event_id: str
    condition_id: str
    token_id: str
    side: str
    entry_ms: int
    end_ms: int
    side_outcome: str | None = None
    open_price: Decimal | None = None
    min_bid: Decimal | None = None
    min_bid_ms: int | None = None
    worst_sell5: Decimal | None = None
    worst_sell5_ms: int | None = None
    worst_sell5_method: str | None = None
    worst_sell5_btc: Decimal | None = None
    samples: int = 0
    against_samples: int = 0
    book_misses: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class PositionExcursionTracker:
    def __init__(
        self,
        *,
        repo: Any,
        positions: Callable[[], Iterable[dict[str, Any]]],
        market: Callable[[str], dict[str, Any] | None],
        side_outcome: Callable[[dict[str, Any], str], str | None],
        book: Callable[[str], dict[str, Any] | None],
        btc: Callable[[], Any],
        clock_ms: Callable[[], int] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.repo = repo
        self._positions = positions
        self._market = market
        self._side_outcome = side_outcome
        self._book = book
        self._btc = btc
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._logger = logger
        self._tracks: dict[str, _Track] = {}
        self._done: set[str] = set()
        self.samples = 0
        self.written = 0
        self.last_error = ""

    # ----------------------------------------------------------- RAM only
    def _open_price(self, track: _Track) -> Decimal | None:
        if track.open_price is not None:
            return track.open_price
        provider = self._btc()
        start = window_start_from_event_id(track.event_id)
        if provider is None or start is None:
            return None
        tick = provider.reference_open(start)
        track.open_price = tick.price if tick is not None else None
        return track.open_price

    def _discover(self, now_ms: int) -> None:
        for position in self._positions():
            position_id = str(position.get("position_id") or "")
            if not position_id or position_id in self._tracks or position_id in self._done:
                continue
            event_id = str(position.get("event_id") or "")
            start = window_start_from_event_id(event_id)
            if start is None:
                continue
            end_ms = (start + WINDOW_SECONDS) * 1000
            if now_ms >= end_ms or len(self._tracks) >= _MAX_TRACKED:
                continue  # old / closed-market positions (DUST etc.) are not tracked
            entry_ms = _iso_ms(position.get("created_at")) or now_ms
            side = str(position.get("outcome") or position.get("side") or "").upper()
            track = _Track(
                position_id=position_id, event_id=event_id,
                condition_id=str(position.get("condition_id") or ""),
                token_id=str(position.get("token_id") or ""), side=side,
                entry_ms=min(entry_ms, now_ms), end_ms=end_ms,
            )
            market = self._market(track.condition_id)
            if market:
                track.side_outcome = self._side_outcome(market, side)
            self._tracks[position_id] = track

    def _sample(self, track: _Track, now_ms: int) -> None:
        track.samples += 1
        book = self._book(track.token_id) if track.token_id else None
        best_bid = decimal_value((book or {}).get("best_bid"))
        if best_bid is None:
            track.book_misses += 1
            return
        if track.min_bid is None or best_bid < track.min_bid:
            track.min_bid, track.min_bid_ms = best_bid, now_ms
        provider = self._btc()
        current = provider.current() if provider is not None else None
        delta = directional(
            track.side_outcome,
            current.price if current is not None else None,
            self._open_price(track),
        )
        if delta is None or delta >= 0:
            return
        track.against_samples += 1
        walk = book_walk_detail((book or {}).get("bids") or [], SELL_SIZE, best_bid=best_bid)
        if walk.vwap is None:
            return
        if track.worst_sell5 is None or walk.vwap < track.worst_sell5:
            track.worst_sell5 = walk.vwap
            track.worst_sell5_ms = now_ms
            track.worst_sell5_method = walk.method
            track.worst_sell5_btc = current.price if current is not None else None

    def sample_once(self, now_ms: int | None = None) -> list[_Track]:
        """One RAM-only pass; returns the tracks whose market has closed."""
        now = self._clock_ms() if now_ms is None else int(now_ms)
        self.samples += 1
        self._discover(now)
        finished: list[_Track] = []
        for position_id, track in list(self._tracks.items()):
            if now < track.end_ms:
                self._sample(track, now)
            elif now >= track.end_ms + FINALIZE_GRACE_MS:
                finished.append(self._tracks.pop(position_id))
                self._done.add(position_id)
        if len(self._done) > 512:
            self._done = set(list(self._done)[-256:])
        return finished

    def summary(self, track: _Track) -> dict[str, Any]:
        """Final values; BTC extreme from every buffered tick of the hold."""
        open_price = self._open_price(track)
        provider = self._btc()
        extreme: Decimal | None = None
        extreme_price: Decimal | None = None
        extreme_ms: int | None = None
        ticks = (
            provider.ticks_between(track.entry_ms, track.end_ms)
            if provider is not None and hasattr(provider, "ticks_between") else []
        )
        for tick in ticks:
            delta = directional(track.side_outcome, tick.price, open_price)
            if delta is not None and (extreme is None or delta < extreme):
                extreme, extreme_price, extreme_ms = delta, tick.price, tick.ts_ms
        return {
            "position_id": track.position_id,
            "side_outcome": track.side_outcome,
            "entry_at": _iso(track.entry_ms),
            "window_end_at": _iso(track.end_ms),
            "btc_open_price": _text(open_price),
            "min_bid": _text(track.min_bid),
            "min_bid_at": _iso(track.min_bid_ms),
            "worst_sell5_vwap": _text(track.worst_sell5),
            "worst_sell5_at": _iso(track.worst_sell5_ms),
            "worst_sell5_method": track.worst_sell5_method,
            "worst_sell5_btc_price": _text(track.worst_sell5_btc),
            "sell_size": _text(SELL_SIZE),
            "btc_extreme_delta_usd": _text(extreme),
            "btc_extreme_price": _text(extreme_price),
            "btc_extreme_at": _iso(extreme_ms),
            "btc_ticks": len(ticks),
            "samples": track.samples,
            "against_samples": track.against_samples,
            "book_misses": track.book_misses,
        }

    # ------------------------------------------------------ off-loop write
    def write(self, track: _Track) -> None:
        params = self.summary(track)
        self.repo.timeline(
            severity="INFO", category="MEASUREMENT", component="strategy",
            source="position_excursion", event_id=track.event_id,
            condition_id=track.condition_id, token_id=track.token_id,
            side=track.side, deal_id=track.position_id,
            requested_action="MEASURE", reason_code=REASON_CODE,
            result_status="RECORDED", parameters_json=params,
        )
        self.written += 1

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), SAMPLE_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
            try:
                finished = self.sample_once()
            except Exception as exc:  # measurement must never hurt trading
                self.last_error = f"EXCURSION_SAMPLE:{type(exc).__name__}:{exc}"[:500]
                continue
            for track in finished:
                try:
                    await asyncio.to_thread(self.write, track)
                except Exception as exc:
                    self.last_error = f"EXCURSION_WRITE:{type(exc).__name__}:{exc}"[:500]
                    if self._logger is not None:
                        self._logger.warning("position excursion write failed: %s", exc)

    def stats(self) -> dict[str, Any]:
        return {
            "tracked": len(self._tracks), "samples": self.samples,
            "written": self.written, "last_error": self.last_error,
        }
