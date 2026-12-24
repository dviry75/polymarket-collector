"""The incremental import asks the CLOB only for recent trades (``after``)."""
from __future__ import annotations

import base64
from datetime import datetime, timezone

import httpx
import pytest

from scripts import ingest_external_fills as ingest

CONFIG = {
    "api_key": "k", "api_secret": base64.urlsafe_b64encode(b"secret").decode(),
    "api_passphrase": "p", "signer_address": "0x1", "proxy_wallet": "0x2",
    "clob_host": "https://clob.test", "data_host": "https://data.test",
}
WATERMARK = "2026-12-24T11:18:02+00:00"
AFTER = int(datetime(2026, 12, 23, 11, 18, 2, tzinfo=timezone.utc).timestamp())


def _serve(monkeypatch, handler):
    seen: list[httpx.Request] = []

    def record(request):
        seen.append(request)
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(
        ingest.httpx, "Client",
        lambda **kw: real(transport=httpx.MockTransport(record), **kw),
    )
    return seen


def _trade(trade_id, when):
    return {"id": trade_id, "match_time": str(when)}


def test_incremental_request_is_bounded_on_every_page(monkeypatch):
    pages = {
        None: {"data": [_trade("b", AFTER + 90_000)], "next_cursor": "MTAw"},
        "MTAw": {"data": [_trade("a", AFTER + 50)], "next_cursor": "LTE="},
    }
    seen = _serve(monkeypatch, lambda rq: httpx.Response(
        200, json=pages[rq.url.params.get("next_cursor")]))
    trades, truncated = ingest.fetch_clob_incremental(
        CONFIG, watermark_iso=WATERMARK, full=False)
    assert [t["id"] for t in trades] == ["b", "a"]
    assert truncated is False
    assert [rq.url.params["after"] for rq in seen] == [str(AFTER)] * 2
    assert [rq.url.params.get("next_cursor") for rq in seen] == [None, "MTAw"]


@pytest.mark.parametrize("data", [[], None])
def test_no_recent_trades_is_a_clean_empty_run(monkeypatch, data):
    _serve(monkeypatch, lambda rq: httpx.Response(
        200, json={"data": data, "next_cursor": "LTE="}))
    assert ingest.fetch_clob_incremental(
        CONFIG, watermark_iso=WATERMARK, full=False) == ([], False)


def test_backfill_and_first_run_stay_unbounded(monkeypatch):
    seen = _serve(monkeypatch, lambda rq: httpx.Response(
        200, json={"data": [], "next_cursor": "LTE="}))
    ingest.fetch_clob_incremental(CONFIG, watermark_iso=WATERMARK, full=True)
    ingest.fetch_clob_incremental(CONFIG, watermark_iso=None, full=False)
    assert all("after" not in rq.url.params for rq in seen) and len(seen) == 2


def test_server_error_still_fails_the_run(monkeypatch):
    _serve(monkeypatch, lambda rq: httpx.Response(500, json={"error": "x"}))
    with pytest.raises(httpx.HTTPStatusError):
        ingest.fetch_clob_incremental(CONFIG, watermark_iso=WATERMARK, full=False)
