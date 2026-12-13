"""Deal table "split" view: shares sold by an exit vs shares held to
resolution, with each half's result (split exits, 2026-12-13)."""

from live.dashboard_read_model import deal_split_view


def _deal(**kw):
    base = {
        "buy_size": 10.0, "buy_notional_usd": 7.4, "buy_fees_usd": 0.1,
        "sell_size": 5.0, "sell_notional_usd": 3.2, "sell_fees_usd": 0.05,
        "outcomes": "Up", "market_outcome": "Up",
    }
    base.update(kw)
    return base


def test_stop_half_and_won_held_half():
    view = deal_split_view(_deal(), {"STOP_066": 5.0})
    assert view["is_split"] is True
    assert (view["sold_shares"], view["held_shares"]) == (5.0, 5.0)
    assert view["exit_type"] == "STOP"
    assert view["sold_price"] == 0.64
    assert view["cost_per_share"] == 0.75
    assert view["sold_pnl_usd"] == round(3.2 - 0.05 - 5 * 0.75, 2)   # -0.60
    assert view["held_result"] == "won"
    assert view["held_pnl_usd"] == round(5 - 5 * 0.75, 2)            # +1.25


def test_tp_half_and_lost_held_half():
    view = deal_split_view(
        _deal(sell_notional_usd=4.8, sell_fees_usd=0.0, market_outcome="Down"),
        {"TAKE_PROFIT": 5.0},
    )
    assert view["exit_type"] == "TP"
    assert view["held_result"] == "lost"
    assert view["held_pnl_usd"] == -3.75


def test_all_held_and_unresolved():
    view = deal_split_view(
        _deal(sell_size=0.0, sell_notional_usd=0.0, sell_fees_usd=0.0, market_outcome=None),
        {},
    )
    assert view["is_split"] is False
    assert view["held_shares"] == 10.0 and view["sold_shares"] == 0.0
    assert view["exit_type"] is None and view["held_result"] is None
    assert view["held_pnl_usd"] is None


def test_old_fully_sold_deal_is_not_split():
    view = deal_split_view(_deal(buy_size=8.0, sell_size=8.0, sell_notional_usd=5.0), {"STOP_066": 8.0})
    assert view["is_split"] is False
    assert view["held_shares"] == 0.0 and view["held_result"] is None


def test_emergency_and_mixed_labels():
    assert deal_split_view(_deal(), {"EMERGENCY_060": 5.0})["exit_type"] == "EMERGENCY"
    assert deal_split_view(_deal(), {"STOP_066": 3.0, "TAKE_PROFIT": 2.0})["exit_type"] == "STOP+TP"


def test_no_buy_no_view():
    assert deal_split_view({"buy_size": 0}, {}) is None


def test_deal_history_items_carry_the_split_with_exit_purpose():
    import sqlite3
    import tempfile

    from live.dashboard_read_model import DashboardReadModel, resolve_window
    from live.repository import LiveRepository
    from scripts.migrate_external_fills import DDL
    from test_dashboard_v1 import NOW, build_db, seed_verified_lifecycle

    with tempfile.TemporaryDirectory() as tmp:
        repo, _config = build_db(tmp)
        seed_verified_lifecycle(repo)
        slug = "btc-updown-5m-1786529400"
        with sqlite3.connect(repo.db_path) as conn:
            conn.executescript(DDL)
            for trade, side, price, size in (("b1", "BUY", 0.74, 10), ("s1", "SELL", 0.64, 5)):
                conn.execute(
                    "INSERT INTO external_fills(trade_id,condition_id,event_slug,side,price,size,"
                    "notional_usd,fee_usd,matched_at,raw_json,ingested_at,outcome)"
                    " VALUES(?,'condition-t1',?,?,?,?,?,0,'2026-08-12T10:00:03+00:00','{}',"
                    "'2026-08-12T10:00:04+00:00','Up')",
                    (trade, slug, side, price, size, price * size),
                )
            conn.execute(
                "INSERT INTO live_strategy_intents(intent_id,correlation_id,event_id,condition_id,"
                "action,purpose,state,filled_shares_text,created_at,updated_at)"
                " VALUES('stop-1','stop-1',?, 'condition-t1','EXIT','STOP_066','FILLED','5',"
                "'2026-08-12T10:00:03+00:00','2026-08-12T10:00:03+00:00')",
                (slug,),
            )
        model = DashboardReadModel(LiveRepository(repo.db_path, query_only=True))
        item = model.external_deal_history(resolve_window("today", now=NOW))["items"][0]
        split = item["split"]
        assert split["is_split"] is True
        assert (split["sold_shares"], split["held_shares"]) == (5.0, 5.0)
        assert split["exit_type"] == "STOP"
        assert split["sold_price"] == 0.64


def test_excel_split_text_mirrors_the_cell():
    from live.deal_table_export import split_text

    text, tone = split_text(deal_split_view(_deal(), {"STOP_066": 5.0}))
    assert text == "נמכרו 5 · STOP 0.64 (-0.60$) | הוחזקו 5 · ניצח (+1.25$)"
    assert tone == "positive"
    text, tone = split_text(deal_split_view(
        _deal(sell_size=0.0, sell_notional_usd=0.0, sell_fees_usd=0.0, market_outcome=None), {},
    ))
    assert text == "הוחזקו 10 · ממתין להכרעה" and tone == ""
    assert split_text(None) == ("—", "")
