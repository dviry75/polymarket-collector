"""Additive, rebuildable read indexes; no research rows or schema versions change."""

INSTANCE_IDENTITY_INDEX = 'demo_v2_read_instances_identity'

INDEXES = {
    INSTANCE_IDENTITY_INDEX: ('demo_v2_instances', 'id,definition_id,starts_at,ends_at'),
    'demo_v2_read_positions_time': ('demo_v2_positions', 'entry_at DESC,id DESC'),
    'demo_v2_read_positions_summary': ('demo_v2_positions',
        'rule_id,status,result,buy_fee_text,sell_fee_text,net_pnl_text,instance_id,side,entry_at,id'),
    'demo_v2_read_positions_instance': ('demo_v2_positions',
        'instance_id,status,side,rule_id,entry_at,id,result,buy_fee_text,sell_fee_text'),
    'demo_v2_read_ledger_rule': ('demo_v2_ledger', 'rule_id,amount_text'),
    'demo_v2_read_ledger_position': ('demo_v2_ledger', 'position_id,amount_text'),
}


def ensure(database):
    """Install missing indexes atomically before workers start; validate existing ones.

    The financial schema/checksum and historical records remain compatible with
    the previous release. Old code can also use these indexes after rollback.
    """
    statements = {name: f'CREATE INDEX {name} ON {table}({columns})'
                  for name, (table, columns) in INDEXES.items()}

    def missing(conn):
        result = []
        for name, statement in statements.items():
            row = conn.execute('SELECT sql FROM sqlite_master WHERE type=? AND name=?',
                               ('index', name)).fetchone()
            if row is None:
                result.append(statement)
            elif ''.join(row[0].split()).lower() != ''.join(statement.split()).lower():
                raise ValueError('Unexpected DEMO read index definition: ' + name)
        return result

    with database.connect() as conn:
        if not missing(conn):
            return
    with database.transaction() as conn:
        for statement in missing(conn):
            conn.execute(statement)
