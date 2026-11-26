"""Entry-version 30-second SL opt-in; isolated simulated positions only."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from pydantic import ValidationError

from demo_v2.domain.trading import RuleSpec
from demo_v2.engine import DemoEngine
from demo_v2.decision_worker import CachedEngine, HotRepository
from conftest import quote


def setup(repository, market, cached, delay=True):
    rule = repository.create_rule(RuleSpec(name='delay', markets=(market.definition.key,),
        entry_trigger='0.74', stop_loss='0.66', take_profit='0.96',
        stop_loss_delay_enabled=delay))
    now = [datetime.now(timezone.utc)]
    repo = HotRepository(repository.database) if cached else repository
    worker = CachedEngine(repo, clock=lambda: now[0]) if cached else DemoEngine(repo, clock=lambda: now[0])
    worker.begin_generation(repository.next_generation())
    worker.process(quote(at=now[0]), market)
    return rule, worker, now, now[0]


@pytest.mark.parametrize('cached', [False, True])
def test_blocks_before_boundary_and_exits_at_observed_bid_at_exactly_30_seconds(repository, market, cached):
    rule, worker, now, entered = setup(repository, market, cached)
    for seq, elapsed in enumerate([0.5, 29.999999, 30], 2):
        now[0] = entered+timedelta(seconds=elapsed)
        worker.process(quote(seq, ask='0.70', bid='0.63', at=now[0]), market)
        p = repository.positions()[0]
        assert p['status'] == ('CLOSED' if elapsed == 30 else 'OPEN')
    assert p['exit_reason'] == 'STOP_LOSS' and p['exit_price_text'] == '0.63'
    assert p['net_pnl_text'] == '-0.686'


@pytest.mark.parametrize('cached', [False, True])
def test_short_dip_is_not_latched_or_replayed(repository, market, cached):
    _, worker, now, entered = setup(repository, market, cached)
    for seq, (seconds, bid) in enumerate([(10,'0.60'), (30,'0.70'), (31,'0.65')], 2):
        now[0] = entered+timedelta(seconds=seconds)
        worker.process(quote(seq, ask='0.72', bid=bid, at=now[0]), market)
        assert repository.positions()[0]['status'] == ('CLOSED' if seconds == 31 else 'OPEN')
    assert repository.positions()[0]['exit_price_text'] == '0.65'


@pytest.mark.parametrize('cached', [False, True])
def test_take_profit_stays_immediate(repository, market, cached):
    _, worker, now, entered = setup(repository, market, cached)
    now[0] = entered+timedelta(seconds=1)
    worker.process(quote(2, ask='0.98', bid='0.97', at=now[0]), market)
    p = repository.positions()[0]
    assert p['exit_reason'] == 'TAKE_PROFIT' and p['exit_price_text'] == '0.97'


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('initial_delay', [False, True])
def test_edits_and_disable_do_not_change_entry_version_delay(repository, market, cached, initial_delay):
    rule, worker, now, entered = setup(repository, market, cached, initial_delay)
    repository.update_rule(rule['id'], rule['spec'].model_copy(update={
        'stop_loss_delay_enabled': not initial_delay, 'enabled': False}))
    if cached: worker.refresh()
    now[0] = entered+timedelta(seconds=1)
    worker.process(quote(2, ask='0.70', bid='0.63', at=now[0]), market)
    assert repository.positions()[0]['status'] == ('OPEN' if initial_delay else 'CLOSED')


@pytest.mark.parametrize('cached', [False, True])
def test_recovery_uses_durable_entry_timestamp_and_fresh_quotes(repository, market, cached):
    _, worker, now, entered = setup(repository, market, cached)
    repo = HotRepository(repository.database) if cached else repository
    recovered = CachedEngine(repo, clock=lambda: now[0]) if cached else DemoEngine(repo, clock=lambda: now[0])
    recovered.begin_generation(repository.next_generation())
    now[0] = entered+timedelta(seconds=20)
    recovered.process(quote(generation=2, ask='0.70', bid='0.60', at=now[0]), market)
    assert repository.positions()[0]['status'] == 'OPEN'
    now[0] = entered+timedelta(seconds=40)
    recovered.process(quote(2, generation=2, ask='0.70', bid='0.63', at=now[0]-timedelta(seconds=6)), market)
    assert repository.positions()[0]['status'] == 'OPEN'
    recovered.begin_generation(repository.next_generation())
    recovered.process(quote(generation=3, ask='0.70', bid='0.64', at=now[0]), market)
    assert repository.positions()[0]['exit_price_text'] == '0.64'


def test_legacy_snapshot_without_field_keeps_immediate_stop_loss(repository, market):
    from unittest.mock import patch
    from demo_v2.persistence.repository import dump
    def legacy_dump(value):
        if isinstance(value, RuleSpec):
            raw = value.model_dump(mode='json'); raw.pop('stop_loss_delay_enabled')
            return json.dumps(raw)
        return dump(value)
    with patch('demo_v2.persistence.repository.dump', side_effect=legacy_dump):
        rule, _, now, entered = setup(repository, market, False, delay=False)
    assert repository.rule(rule['id'])['spec'].stop_loss_delay_enabled is False
    worker = DemoEngine(repository, clock=lambda: now[0])
    worker.begin_generation(repository.next_generation())
    now[0] = entered+timedelta(seconds=1)
    worker.process(quote(generation=2, ask='0.70', bid='0.63', at=now[0]), market)
    assert repository.positions()[0]['exit_reason'] == 'STOP_LOSS'


def test_resolution_is_not_delayed(repository, market):
    from demo_v2.domain.models import OfficialResolution
    _, _, now, entered = setup(repository, market, False)
    assert repository.resolve(OfficialResolution(market.instance_id,market.up_token_id,
        entered+timedelta(seconds=1),'FAKE_OFFICIAL')) == 1
    p = repository.positions()[0]
    assert p['exit_reason'] == 'MARKET_RESOLUTION' and p['sell_fee_text'] == '0'


def test_delay_is_opt_in_strict_boolean_and_requires_stop_loss():
    values = dict(name='rule',markets=('ETH-1h',),entry_trigger='0.74')
    assert RuleSpec(**values).stop_loss_delay_enabled is False
    for invalid in [True, 'true', 1, None]:
        with pytest.raises(ValidationError):
            RuleSpec(**values, stop_loss_delay_enabled=invalid)
    assert RuleSpec(**values,stop_loss='0.66',stop_loss_delay_enabled=True).stop_loss_delay_enabled


@pytest.mark.parametrize('cached', [False, True])
def test_each_concurrent_position_has_its_own_entry_timer(repository, market, cached):
    rule, worker, now, entered = setup(repository, market, cached)
    repository.update_rule(rule['id'],rule['spec'].model_copy(update={'entry_frequency':2}))
    if cached: worker.refresh()
    for seq, elapsed, ask in [(2,9,'0.73'),(3,10,'0.74')]:
        now[0]=entered+timedelta(seconds=elapsed)
        worker.process(quote(seq,ask=ask,bid='0.72',at=now[0]),market)
    assert len(repository.positions()) == 2
    now[0]=entered+timedelta(seconds=30)
    worker.process(quote(4,ask='0.70',bid='0.63',at=now[0]),market)
    assert len(repository.positions(status='CLOSED')) == 1
    assert len(repository.positions(status='OPEN')) == 1
    now[0]=entered+timedelta(seconds=40)
    worker.process(quote(5,ask='0.70',bid='0.62',at=now[0]),market)
    assert len(repository.positions(status='CLOSED')) == 2


@pytest.mark.parametrize('cached', [False,True])
@pytest.mark.parametrize('seconds', [1,15,47,120,3600])
def test_configurable_delay_boundary(repository,market,cached,seconds):
    rule,worker,now,entered=setup(repository,market,cached)
    # A second rule has its own selected delay, captured before its entry.
    repository.update_rule(rule['id'],rule['spec'].model_copy(update={'enabled':False}))
    custom=repository.create_rule(RuleSpec(name='custom',markets=(market.definition.key,),
        entry_trigger='0.75',stop_loss='0.66',stop_loss_delay_enabled=True,stop_loss_delay_seconds=seconds))
    if cached:worker.refresh()
    now[0]=entered+timedelta(seconds=1)
    worker.process(quote(2,ask='0.75',at=now[0]),market)
    custom_entry=now[0]
    for seq,offset in [(3,seconds-0.000001),(4,seconds)]:
        now[0]=custom_entry+timedelta(seconds=offset)
        worker.process(quote(seq,ask='0.70',bid='0.63',at=now[0]),market)
        assert repository.positions(rule_id=custom['id'])[0]['status']==('OPEN' if seq==3 else 'CLOSED')


@pytest.mark.parametrize('seconds',[0,-1,3601,1.5,'30',True,None])
def test_delay_duration_rejects_invalid_values(seconds):
    with pytest.raises(ValidationError):
        RuleSpec(name='bad',markets=('ETH-1h',),entry_trigger='0.74',stop_loss='0.66',
            stop_loss_delay_enabled=True,stop_loss_delay_seconds=seconds)
