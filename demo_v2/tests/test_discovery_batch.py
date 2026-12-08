"""Discovery commits/refreshes once per cycle without changing market safety."""
import asyncio
from dataclasses import replace

import pytest

from demo_v2.domain.models import market_definitions
from demo_v2.providers.discovery import GammaDiscovery,parse_instance
from demo_v2.providers.contracts import Providers
from test_public_pipeline import event_for,NOW
from test_runtime import runtime


def test_discovery_cycle_sends_one_writer_command_for_all_21_families(repository):
    found=[];metadata={}
    for index,d in enumerate(market_definitions(),1):
        i,m=parse_instance(event_for(d,index),d,d.key,NOW)
        found.append(i);metadata[i.instance_id]=m
    class Discovery:
        issues={}
        async def discover(self,definitions):return found
    provider=Discovery();provider.metadata=metadata
    worker=runtime(repository,Providers(discovery=provider));worker.clock=lambda:NOW
    calls=[]
    async def command(name,entries):
        calls.append(name)
        assert name=='upsert_instances'
        repository.upsert_instances(entries)
    worker.command=command
    asyncio.run(worker.discover_once())
    assert calls==['upsert_instances'] and len(worker.current)==21
    assert len(repository.instances())==21
    assert all(repository.instance(i.instance_id)['up_token_id']==i.up_token_id for i in found)


def test_discovery_batch_rolls_back_every_market_if_any_identity_changes(repository,market):
    candidate=replace(market,instance_id='new-instance',external_id='new-external',condition_id='new-condition',
                      up_token_id='new-up',down_token_id='new-down')
    changed=replace(market,up_token_id='different-identity')
    with pytest.raises(ValueError,match='immutable market identity'):
        repository.upsert_instances([(candidate,{}),(changed,{})])
    assert [i['id'] for i in repository.instances()]==[market.instance_id]
    assert repository.instance(market.instance_id)['up_token_id']==market.up_token_id
