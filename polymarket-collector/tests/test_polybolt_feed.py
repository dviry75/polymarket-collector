"""PolyBolt BTC feed (replaced RTDS price topics on 2026-11-30)."""

import asyncio
import json
from decimal import Decimal

from live.btc_reference_feed import (
    PolyBoltProvider,
    build_btc_reference_provider,
    parse_polybolt_message,
    polybolt_auth_message,
    polybolt_subscribe_message,
)

CREDS = {"apiKey": "k", "secret": "s", "passphrase": "p"}

# Shapes as observed live on 2026-12-06 (snapshot) and documented (update).
SPOT_SNAPSHOT = (
    '{"v":1,"channel":"price.crypto","seq":1,"ts":1796570528000,"snapshot":true,'
    '"payload":{"data":[{"full_accuracy_value":"46178.017918805","timestamp":1796570410000,'
    '"value":46178.017918805},{"full_accuracy_value":"46170.140310565","timestamp":1796570411000,'
    '"value":46170.140310565}],"symbol":"btcusd","source":"chainlink"}}'
)
TWAP_SNAPSHOT = (
    '{"v":1,"channel":"price.crypto.twap","seq":1,"ts":1796570528000,"snapshot":true,'
    '"payload":{"data":[{"full_accuracy_value":"46173.1947493451","timestamp":1796570400000,'
    '"value":46173.1947493451}],"symbol":"btcusd","window_seconds":60}}'
)


def spot_update(ts, value="46180.5"):
    return json.dumps({
        "v": 1, "channel": "price.crypto", "seq": 2, "ts": ts,
        "payload": {"symbol": "btcusd", "value": float(value), "full_accuracy_value": value,
                    "timestamp": ts, "source": "chainlink"},
    })


def test_messages_pin_chainlink_and_send_credentials():
    sub = json.loads(polybolt_subscribe_message())
    assert sub["op"] == "subscribe"
    assert sub["subscriptions"] == [
        {"channel": "price.crypto", "filter": {"symbol": "btcusd", "provider": "chainlink"}},
        {"channel": "price.crypto.twap",
         "filter": {"symbol": "btcusd", "window_seconds": 60, "provider": "chainlink"}},
    ]
    auth = json.loads(polybolt_auth_message(CREDS))
    assert auth == {"op": "auth", "rid": "a1", "auth": CREDS}
    auth = json.loads(polybolt_auth_message({**CREDS, "chainlink_api_key": "cl"}))
    assert auth["chainlink_api_key"] == "cl" and auth["auth"] == CREDS


def test_parse_snapshot_update_and_control():
    snap = parse_polybolt_message(SPOT_SNAPSHOT)
    assert snap["kind"] == "snapshot" and snap["stream"] == "spot"
    assert snap["ticks"][0] == (1796570410000, Decimal("46178.017918805"))
    twap = parse_polybolt_message(TWAP_SNAPSHOT)
    assert twap["stream"] == "twap" and twap["ticks"] == [(1796570400000, Decimal("46173.1947493451"))]
    upd = parse_polybolt_message(spot_update(1796570412000))
    assert upd["kind"] == "update" and upd["ticks"] == [(1796570412000, Decimal("46180.5"))]
    ctl = parse_polybolt_message('{"op":"error","channel":"price.crypto","rid":"s1","code":"auth_required"}')
    assert ctl["kind"] == "control" and ctl["op"] == "error" and ctl["code"] == "auth_required"


def test_parse_rejects_other_symbol_and_fallback_provider():
    other = json.loads(spot_update(1))
    other["payload"]["symbol"] = "ethusd"
    assert parse_polybolt_message(json.dumps(other))["kind"] == "ignore"
    fallback = json.loads(spot_update(1))
    fallback["payload"]["source"] = "binance"
    assert parse_polybolt_message(json.dumps(fallback))["kind"] == "ignore"


def test_full_accuracy_disagreeing_with_value_counts_a_mismatch():
    frame = json.loads(spot_update(5))
    frame["payload"]["full_accuracy_value"] = "47000"
    parsed = parse_polybolt_message(json.dumps(frame))
    assert parsed["precision_mismatch"] == 1
    assert parsed["ticks"] == [(5, Decimal("46180.5"))]


class _FakeSocket:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(3600)


def _run(provider, sockets, until):
    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(provider.run(stop))
        for _ in range(300):
            await asyncio.sleep(0.01)
            if until():
                break
        stop.set()
        await asyncio.wait_for(task, 2)
    asyncio.run(scenario())


def test_session_authenticates_subscribes_and_ingests():
    sockets = []
    frames = [
        '{"op":"authed","rid":"a1"}',
        '{"op":"subscribed","channel":"price.crypto","rid":"s1","provider":"chainlink"}',
        '{"op":"subscribed","channel":"price.crypto.twap","rid":"s1","provider":"chainlink"}',
        SPOT_SNAPSHOT, TWAP_SNAPSHOT, spot_update(1796570412000),
    ]

    def connect(_url):
        sock = _FakeSocket(frames if not sockets else [])
        sockets.append(sock)
        return sock

    provider = PolyBoltProvider(connect=connect, credentials=lambda: dict(CREDS),
                                stall_seconds=5, max_backoff_seconds=0.01)
    _run(provider, sockets, lambda: provider.state.ticks_total >= 1)
    sent = sockets[0].sent
    assert json.loads(sent[0])["op"] == "auth"
    assert sent[1] == polybolt_subscribe_message()
    assert provider.state.ticks_total == 1
    assert provider.state.backfilled == 2
    assert provider.twap_state.current().price == Decimal("46173.1947493451")
    assert provider.current().price == Decimal("46180.5")
    assert provider.provider_ack == {"price.crypto": "chainlink", "price.crypto.twap": "chainlink"}


def test_auth_error_reconnects_with_backoff_and_no_ticks():
    sockets = []

    def connect(_url):
        sock = _FakeSocket(['{"op":"error","rid":"a1","code":"auth_invalid"}'])
        sockets.append(sock)
        return sock

    provider = PolyBoltProvider(connect=connect, credentials=lambda: dict(CREDS),
                                stall_seconds=5, max_backoff_seconds=0.01)
    _run(provider, sockets, lambda: len(sockets) >= 2)
    assert len(sockets) >= 2
    assert provider.last_error.endswith("AUTH_auth_invalid")
    assert provider.current() is None
    assert all(len(sock.sent) == 1 for sock in sockets)  # never subscribed


def test_missing_credentials_never_connects_anything_useful():
    sockets = []

    def connect(_url):
        sock = _FakeSocket([])
        sockets.append(sock)
        return sock

    provider = PolyBoltProvider(connect=connect, credentials=lambda: None,
                                stall_seconds=5, max_backoff_seconds=0.01)
    _run(provider, sockets, lambda: len(sockets) >= 2)
    assert "CREDENTIALS_MISSING" in provider.last_error
    assert all(sock.sent == [] for sock in sockets)


def test_subscription_error_and_stall_trigger_reconnect():
    sockets = []

    def connect(_url):
        frames = ['{"op":"authed","rid":"a1"}']
        if not sockets:
            frames.append('{"op":"error","channel":"price.crypto","rid":"s1","code":"chainlink_key_required"}')
        sock = _FakeSocket(frames)
        sockets.append(sock)
        return sock

    provider = PolyBoltProvider(connect=connect, credentials=lambda: dict(CREDS),
                                stall_seconds=0.2, max_backoff_seconds=0.01)
    _run(provider, sockets, lambda: provider.stalls >= 1 and len(sockets) >= 3)
    assert len(sockets) >= 3
    assert provider.stalls >= 1


def test_polybolt_is_the_default_provider():
    class Cfg:
        btc_open_tick_max_offset_ms = 2000
        btc_feed_stall_seconds = 10

    assert build_btc_reference_provider(Cfg()).name == "polybolt"
    from live.config import LiveConfig
    assert LiveConfig().btc_feed_provider == "polybolt"
