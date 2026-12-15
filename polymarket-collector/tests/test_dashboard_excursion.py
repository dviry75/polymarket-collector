"""Deal table: lowest bid, worst 5-share sale while BTC was against us, and
BTC's furthest point against us - read from the trader's POSITION_EXCURSION
timeline rows (2026-12-15)."""

import json
import sqlite3
import tempfile

from live.dashboard_read_model import DashboardReadModel, resolve_window
from live.deal_table_export import table_row
from live.repository import LiveRepository
from scripts.migrate_external_fills import DDL
from test_dashboard_v1 import NOW, build_db, seed_verified_lifecycle

SLUG = "btc-updown-5m-1786529400"
PARAMS = {
    "min_bid": "0.58", "min_bid_at": "2026-08-12T10:04:22+00:00",
    "worst_sell5_vwap": "0.556", "worst_sell5_at": "2026-08-12T10:04:22+00:00",
    "worst_sell5_btc_price": "96958", "worst_sell5_method": "ORDER_BOOK_VWAP",
    "sell_size": "5", "btc_extreme_delta_usd": "-42", "btc_extreme_price": "96958",
    "btc_extreme_at": "2026-08-12T10:04:22+00:00", "btc_open_price": "97000",
    "against_samples": 50, "samples": 160,
}


def _items(with_row=True):
    tmp = tempfile.TemporaryDirectory()
    repo, _config = build_db(tmp.name)
    seed_verified_lifecycle(repo)
    with sqlite3.connect(repo.db_path) as conn:
        conn.executescript(DDL)
        conn.execute(
            "INSERT INTO external_fills(trade_id,condition_id,event_slug,side,price,size,"
            "notional_usd,fee_usd,matched_at,raw_json,ingested_at,outcome)"
            " VALUES('b1','condition-t1',?,'BUY',0.74,13,9.62,0,'2026-08-12T10:00:03+00:00',"
            "'{}','2026-08-12T10:00:04+00:00','Up')",
            (SLUG,),
        )
        if with_row:
            conn.execute(
                "INSERT INTO live_audit_timeline(occurred_at,severity,category,component,source,"
                "event_id,result_status,reason_code,parameters_json)"
                " VALUES('2026-08-12T10:05:03+00:00','INFO','MEASUREMENT','strategy',"
                "'position_excursion',?,'RECORDED','POSITION_EXCURSION',?)",
                (SLUG, json.dumps(PARAMS)),
            )
    model = DashboardReadModel(LiveRepository(repo.db_path, query_only=True))
    items = model.external_deal_history(resolve_window("today", now=NOW))["items"]
    tmp.cleanup()
    return items


def test_deal_item_carries_the_three_values():
    (item,) = _items()
    excursion = item["excursion"]
    assert excursion["min_bid"] == 0.58
    assert excursion["worst_sell5_vwap"] == 0.556
    assert excursion["btc_extreme_delta_usd"] == -42
    assert excursion["btc_extreme_price"] == 96958
    assert excursion["worst_sell5_btc_price"] == 96958


def test_deal_without_measurement_has_none():
    (item,) = _items(with_row=False)
    assert item["excursion"] is None
    row = table_row(item)
    assert row["מחיר נמוך"] == (None, "")
    assert row["BTC הכי נגדנו"] == (None, "")


def test_excel_row_shows_the_three_values():
    (item,) = _items()
    row = table_row(item)
    assert row["מחיר נמוך"][0] == 0.58
    assert row["מכירה כשנגדנו (5)"][0] == 0.556
    assert row["BTC הכי נגדנו"] == (-42.0, "negative")
    assert row["BTC הכי נגדנו (מחיר)"][0] == 96958
