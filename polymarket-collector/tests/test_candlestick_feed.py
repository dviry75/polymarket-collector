"""Chainlink CandleStick BTC feed: spot stream plus a TWAP computed here."""

import asyncio
import json
import logging
import time
from decimal import Decimal
from types import SimpleNamespace

import httpx

from live.btc_reference_feed import (
    CandlestickProvider,
    build_btc_reference_provider,
    env_candlestick_credentials,
    parse_candlestick_line,
)

CREDS = {"login": "user-1", "password": "secret-1"}
OPEN = 1798026300  # a 5-minute boundary


def line(ts, price="47000", symbol="BTCUSD", kind="t"):
    return json.dumps({"f": kind, "i": symbol, "p": float(Decimal(price) * 10 ** 18), "t": ts, "s": 1})


def make(**kwargs):
    kwargs.setdefault("credentials", lambda: dict(CREDS))
    return CandlestickProvider(max_backoff_seconds=0.01, **kwargs)


def feed(provider, start, end, price=lambda ts: "47000", step=2):
    for ts in range(start, end + 1, step):
        provider.handle_raw(line(ts, price(ts)))


def test_parse_accepts_only_btc_trades():
    assert parse_candlestick_line(line(OPEN, "47000")) == (OPEN * 1000, Decimal("47000"))
    raw = '{"f":"t","i":"BTCUSD","p":4.543315567457333e+22,"t":1797943023,"s":1}'
    assert parse_candlestick_line(raw) == (1797943023000, Decimal("45433.15567457333"))
    for bad in ('{"heartbeat":1797943024}', "", "x", None, "[]", line(OPEN, symbol="ETHUSD"),
                line(OPEN, kind="h"), line(OPEN, "0"), line(OPEN, "-5"),
                '{"f":"t","i":"BTCUSD","p":1e22,"t":"5"}', '{"f":"t","i":"BTCUSD","p":NaN,"t":5}'):
        assert parse_candlestick_line(bad) is None


def test_open_is_the_time_weighted_average_of_the_minute_before():
    provider = make()
    # 47000 until 31 s before the open, 47060 after: half the shifted minute each.
    feed(provider, OPEN - 80, OPEN, lambda ts: "47000" if ts < OPEN - 31 else "47060")
    # Steps every 2 s: the first 47060 tick is at OPEN-30, 29 s before T-1.
    assert provider.reference_open(OPEN).price == Decimal("47029")
    assert provider.reference_open(OPEN).ts_ms == OPEN * 1000
    assert provider.current().price == Decimal("47060")


def test_open_is_exact_at_the_boundary_when_no_tick_lands_on_it():
    provider = make()
    feed(provider, OPEN - 81, OPEN - 1)
    assert provider.reference_open(OPEN) is None
    provider.handle_raw(line(OPEN + 1, "48000"))
    tick = provider.reference_open(OPEN)
    assert tick.ts_ms == OPEN * 1000 and tick.price == Decimal("47000")


def test_no_open_after_a_hole_or_a_late_start():
    late = make()
    feed(late, OPEN - 40, OPEN + 20)
    assert late.reference_open(OPEN) is None
    hole = make()
    feed(hole, OPEN - 80, OPEN - 30)
    feed(hole, OPEN - 20, OPEN + 20)
    assert hole.reference_open(OPEN) is None
    assert hole.state.gaps == 1
    # Hole across the boundary itself.
    across = make()
    feed(across, OPEN - 80, OPEN - 10)
    feed(across, OPEN + 2, OPEN + 20)
    assert across.reference_open(OPEN) is None


def test_two_second_ticks_are_not_gaps_and_repeats_change_nothing():
    provider = make()
    feed(provider, OPEN - 80, OPEN + 10)
    before = provider.reference_open(OPEN)
    assert provider.state.gaps == 0 and provider.twap_state.gaps == 0
    assert provider.handle_raw(line(OPEN, "50000")) == 0
    assert provider.handle_raw(line(OPEN - 5, "50000")) == 1
    assert provider.reference_open(OPEN) == before


class _Lines(httpx.AsyncByteStream):
    def __init__(self, lines, then="close"):
        self.lines, self.then = lines, then

    async def __aiter__(self):
        for item in self.lines:
            yield (item + "\n").encode()
        if self.then == "drop":
            raise httpx.ReadError("dropped")
        if self.then == "silent":
            raise httpx.ReadTimeout("silent")
        while self.then == "heartbeats":
            await asyncio.sleep(0.02)
            yield b'{"heartbeat":1}\n'


class _Server:
    def __init__(self, streams, auth_status=200, expires_in=86400):
        self.streams, self.auth_status, self.expires_in = list(streams), auth_status, expires_in
        self.auths, self.opened = [], []

    async def __call__(self, request):
        if request.url.path == "/api/v1/authorize":
            self.auths.append((await request.aread()).decode())
            return httpx.Response(self.auth_status, json={
                "s": "ok", "d": {"access_token": f"tok{len(self.auths)}",
                                 "expiration": int(time.time()) + self.expires_in}})
        self.opened.append(request)
        item = self.streams.pop(0) if self.streams else _Lines([], "heartbeats")
        return httpx.Response(item) if isinstance(item, int) else httpx.Response(200, stream=item)


def run(provider, until):
    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(provider.run(stop))
        for _ in range(300):
            await asyncio.sleep(0.01)
            if until():
                break
        else:
            raise AssertionError("condition never met")
        stop.set()
        await asyncio.wait_for(task, 2)
    asyncio.run(scenario())
    assert provider.connected is False


def test_session_logs_in_and_reconnects_with_the_same_token():
    server = _Server([_Lines([line(OPEN)], "drop"), _Lines([line(OPEN + 2)]),
                      _Lines([line(OPEN + 4)], "heartbeats")])
    provider = make(transport=httpx.MockTransport(server))
    run(provider, lambda: provider.state.ticks_total >= 3)
    assert server.auths == ["login=user-1&password=secret-1"]
    first = server.opened[0]
    assert first.url.params["symbol"] == "BTCUSD"
    assert first.headers["authorization"] == "Bearer tok1"
    assert "urllib" not in first.headers["user-agent"]


def test_rejected_or_expiring_token_logs_in_again():
    server = _Server([401, _Lines([line(OPEN)], "heartbeats")])
    provider = make(transport=httpx.MockTransport(server))
    run(provider, lambda: provider.state.ticks_total >= 1)
    assert len(server.auths) == 2
    server = _Server([_Lines([line(OPEN)]), _Lines([line(OPEN + 2)], "heartbeats")], expires_in=60)
    provider = make(transport=httpx.MockTransport(server))
    run(provider, lambda: provider.state.ticks_total >= 2)
    assert len(server.auths) == 2


def test_silent_price_is_a_stall_even_while_heartbeats_arrive():
    for then in ("heartbeats", "silent"):
        server = _Server([_Lines([line(OPEN)], then)])
        provider = make(transport=httpx.MockTransport(server), stall_seconds=0.05)
        run(provider, lambda: provider.stalls >= 1)
        assert provider.last_error == "STALL"


def test_refused_login_and_missing_credentials_never_give_a_price(caplog):
    caplog.set_level(logging.DEBUG)
    server = _Server([], auth_status=401)
    provider = make(transport=httpx.MockTransport(server))
    run(provider, lambda: provider.reconnects >= 2)
    assert provider.last_error == "CandlestickError: AUTH_HTTP_401"
    assert provider.current() is None and not server.opened
    provider = make(transport=httpx.MockTransport(server), credentials=lambda: None)
    run(provider, lambda: provider.reconnects >= 1)
    assert provider.last_error == "CandlestickError: CREDENTIALS_MISSING"
    assert "secret-1" not in caplog.text and "tok1" not in caplog.text


def test_provider_is_chosen_by_setting(monkeypatch):
    provider = build_btc_reference_provider(SimpleNamespace(btc_feed_provider="candlestick"))
    assert isinstance(provider, CandlestickProvider) and provider.name == "candlestick"
    assert build_btc_reference_provider(SimpleNamespace()).name == "polybolt"
    monkeypatch.delenv("CHAINLINK_CANDLESTICK_USER", raising=False)
    monkeypatch.setenv("CHAINLINK_CANDLESTICK_API_KEY", "k")
    assert env_candlestick_credentials() is None
    monkeypatch.setenv("CHAINLINK_CANDLESTICK_USER", " u ")
    assert env_candlestick_credentials() == {"login": "u", "password": "k"}
