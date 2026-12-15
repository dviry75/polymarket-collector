"""Position excursion measurement (2026-12-15): lowest bid, worst 5-share
sale while BTC is against us, BTC's furthest point against us. RAM-only
sampling, one timeline row per position after its market closes, never on
the BUY path."""

import asyncio
import inspect
import json
from decimal import Decimal

from live.btc_reference_feed import BtcReferenceProvider, BtcTick
from live.position_excursion import FINALIZE_GRACE_MS, PositionExcursionTracker
from live.strategy_runtime import LiveStrategyRuntime

START = 1_797_211_500          # window start (s)
END_MS = (START + 300) * 1000
OPEN = Decimal("97000")


class FakeBtc(BtcReferenceProvider):
    def __init__(self):
        super().__init__(clock_ms=lambda: 0)
        self.now = None
        self.ticks = []

    def reference_open(self, window_start):
        return BtcTick(OPEN, window_start * 1000, window_start * 1000)

    def current(self):
        return self.now

    def ticks_between(self, start_ms, end_ms):
        return [t for t in self.ticks if start_ms <= t.ts_ms <= end_ms]


class Repo:
    def __init__(self):
        self.rows = []

    def timeline(self, **row):
        self.rows.append(row)
        return len(self.rows)


def _book(levels):
    bids = [{"price": p, "size": s} for p, s in levels]
    return {"best_bid": bids[0]["price"] if bids else None, "bids": bids}


def _tracker(side_outcome="UP"):
    btc, repo = FakeBtc(), Repo()
    state = {"book": _book([("0.75", "50")])}
    position = {
        "position_id": "pos-1", "event_id": f"btc-updown-5m-{START}",
        "condition_id": "cond-1", "token_id": "tok-1", "outcome": "YES",
        "created_at": "2026-12-14T01:28:20+00:00",  # START + 200 s
    }
    tracker = PositionExcursionTracker(
        repo=repo, positions=lambda: [position], market=lambda c: {"condition_id": c},
        side_outcome=lambda market, side: side_outcome,
        book=lambda token: state["book"], btc=lambda: btc,
    )
    return tracker, btc, repo, state


def _at(seconds):
    return (START + seconds) * 1000


def test_example_one_btc_went_against_us():
    tracker, btc, repo, state = _tracker("UP")
    # 12:03:40-like entry; BTC above open, then below, then recovers
    btc.now = BtcTick(Decimal("97010"), _at(201), _at(201))
    tracker.sample_once(_at(201))
    btc.now = BtcTick(Decimal("96980"), _at(250), _at(250))
    state["book"] = _book([("0.60", "3"), ("0.55", "10")])
    tracker.sample_once(_at(250))
    btc.now = BtcTick(Decimal("96958"), _at(262), _at(262))
    state["book"] = _book([("0.58", "3"), ("0.52", "2"), ("0.50", "10")])
    tracker.sample_once(_at(262))
    btc.now = BtcTick(Decimal("97020"), _at(280), _at(280))
    state["book"] = _book([("0.57", "50")])        # lowest bid, but BTC is for us
    tracker.sample_once(_at(280))
    btc.ticks = [BtcTick(Decimal(p), _at(s), _at(s)) for p, s in
                 (("97010", 201), ("96980", 250), ("96958", 262), ("97020", 280))]
    assert tracker.sample_once(END_MS + 100) == []          # grace not over yet
    finished = tracker.sample_once(END_MS + FINALIZE_GRACE_MS)
    assert len(finished) == 1
    asyncio.run(asyncio.to_thread(tracker.write, finished[0]))
    row = repo.rows[0]
    assert row["reason_code"] == "POSITION_EXCURSION" and row["deal_id"] == "pos-1"
    params = row["parameters_json"]
    assert params["min_bid"] == "0.57"
    assert params["worst_sell5_vwap"] == "0.556"           # (3x0.58 + 2x0.52) / 5
    assert params["worst_sell5_btc_price"] == "96958"
    assert params["btc_extreme_delta_usd"] == "-42"
    assert params["btc_extreme_price"] == "96958"
    assert params["btc_open_price"] == "97000"
    assert params["against_samples"] == 2
    # the position is not tracked again
    assert tracker.sample_once(END_MS + FINALIZE_GRACE_MS + 500) == []


def test_example_two_down_token_btc_never_against():
    tracker, btc, repo, state = _tracker("DOWN")
    for seconds, price in ((210, "96980"), (240, "96992"), (270, "96985")):
        btc.now = BtcTick(Decimal(price), _at(seconds), _at(seconds))
        btc.ticks.append(btc.now)
        state["book"] = _book([("0.71" if seconds == 240 else "0.80", "50")])
        tracker.sample_once(_at(seconds))
    (track,) = tracker.sample_once(END_MS + FINALIZE_GRACE_MS)
    params = tracker.summary(track)
    assert params["min_bid"] == "0.71"
    assert params["worst_sell5_vwap"] is None              # BTC never flipped
    assert params["btc_extreme_delta_usd"] == "8"          # closest: 96992
    assert params["btc_extreme_price"] == "96992"


def test_old_positions_are_not_tracked_and_errors_never_raise():
    tracker, btc, repo, state = _tracker("UP")
    assert tracker.sample_once(END_MS + 10_000) == []      # market already closed
    assert tracker.stats()["tracked"] == 0

    broken = PositionExcursionTracker(
        repo=Repo(), positions=lambda: 1 / 0, market=lambda c: None,
        side_outcome=lambda m, s: None, book=lambda t: None, btc=lambda: None,
    )
    stop = asyncio.Event()

    async def run_briefly():
        task = asyncio.create_task(broken.run(stop))
        await asyncio.sleep(0.7)
        stop.set()
        await task
    asyncio.run(run_briefly())
    assert broken.last_error.startswith("EXCURSION_SAMPLE:ZeroDivisionError")


def test_missing_book_counts_a_miss_and_keeps_none():
    tracker, btc, repo, state = _tracker("UP")
    state["book"] = None
    tracker.sample_once(_at(220))
    (track,) = tracker.sample_once(END_MS + FINALIZE_GRACE_MS)
    params = tracker.summary(track)
    assert params["min_bid"] is None and params["book_misses"] == 1


def test_never_on_the_buy_path():
    runtime_source = inspect.getsource(LiveStrategyRuntime)
    for name in ("_process_event", "_submit_entry", "_entry_worker"):
        method = getattr(LiveStrategyRuntime, name, None)
        if method is not None:
            assert "_excursion" not in inspect.getsource(method), name
    assert "self._excursion.run(self._stop)" in runtime_source
    import live.position_excursion as module
    source = inspect.getsource(module)
    assert "asyncio.to_thread(self.write" in source


def test_writes_a_real_timeline_row_and_reports_health():
    from test_live_full_strategy import build_repo
    temp, base, strategy = build_repo()
    try:
        tracker, btc, _repo, state = _tracker("UP")
        tracker.repo = strategy
        btc.now = BtcTick(Decimal("96990"), _at(230), _at(230))
        btc.ticks = [btc.now]
        tracker.sample_once(_at(230))
        (track,) = tracker.sample_once(END_MS + FINALIZE_GRACE_MS)
        tracker.write(track)
        with base.connect() as conn:
            row = conn.execute(
                "SELECT event_id,deal_id,parameters_json FROM live_audit_timeline "
                "WHERE reason_code='POSITION_EXCURSION'"
            ).fetchone()
        assert row[0] == f"btc-updown-5m-{START}" and row[1] == "pos-1"
        params = json.loads(row[2])
        assert params["btc_extreme_delta_usd"] == "-10"
        assert params["worst_sell5_vwap"] == "0.75"
    finally:
        temp.cleanup()
