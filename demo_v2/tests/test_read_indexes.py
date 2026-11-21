"""History remains authoritative; read indexes avoid loading its wide pages."""
import pytest

from conftest import open_position
from demo_v2.api.read_model import TradeFilter, TradeQuery, kpi, rule_summary, trade_page, _selection
from demo_v2.persistence.read_indexes import INDEXES, ensure


def plan(conn, sql, params=()):
    return ' '.join(row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params))


def test_common_reads_use_narrow_covering_indexes(repository, rule):
    open_position(repository, rule)
    with repository.database.connect() as conn:
        ordered = plan(conn, 'SELECT id,entry_at FROM demo_v2_positions ORDER BY entry_at DESC,id DESC LIMIT 10')
        assert 'COVERING INDEX demo_v2_read_positions_time' in ordered
        assert 'TEMP B-TREE' not in ordered
        for sql, params in [
            ('SELECT result,status,buy_fee_text,sell_fee_text FROM demo_v2_positions', ()),
            ('SELECT status,net_pnl_text FROM demo_v2_positions WHERE rule_id=?', (rule['id'],)),
            ('SELECT amount_text FROM demo_v2_ledger WHERE rule_id=?', (rule['id'],)),
            ('SELECT amount_text FROM demo_v2_ledger WHERE position_id=?', ('fake',)),
        ]:
            assert 'COVERING INDEX demo_v2_read_' in plan(conn, sql, params)
        source,where,params = _selection(conn,TradeFilter(timeframe='5m'))
        filtered = plan(conn, 'SELECT p.result,p.status,p.buy_fee_text,p.sell_fee_text'+source+where,params)
        assert 'COVERING INDEX demo_v2_read_instances_identity' in filtered


def test_additive_upgrade_preserves_history_serials_and_schema_version(repository, rule):
    open_position(repository, rule)
    before = (trade_page(repository, TradeQuery()), kpi(repository, TradeFilter()), rule_summary(repository, rule['id']))
    with repository.database.transaction() as conn:
        for name in INDEXES:
            conn.execute('DROP INDEX ' + name)
        before_schema = [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_schema')]
        before_positions = [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_positions')]
        before_ledger = [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_ledger')]
        before_meta = [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_meta ORDER BY key')]
    repository.database.migrate()
    ensure(repository.database)
    after = (trade_page(repository, TradeQuery()), kpi(repository, TradeFilter()), rule_summary(repository, rule['id']))
    assert before == after
    with repository.database.connect() as conn:
        assert [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_schema')] == before_schema
        assert [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_positions')] == before_positions
        assert [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_ledger')] == before_ledger
        assert [tuple(row) for row in conn.execute('SELECT * FROM demo_v2_meta ORDER BY key')] == before_meta


def test_conflicting_index_is_not_silently_accepted(repository):
    name = next(iter(INDEXES))
    with repository.database.transaction() as conn:
        conn.execute('DROP INDEX ' + name)
        conn.execute('CREATE INDEX ' + name + ' ON demo_v2_positions(status)')
    with pytest.raises(ValueError, match='Unexpected DEMO read index definition'):
        ensure(repository.database)
