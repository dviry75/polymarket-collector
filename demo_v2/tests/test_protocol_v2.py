import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from demo_v2.providers.protocol import market_identity, asset_protocol, ProtocolError, V2_MASK
from demo_v2.providers.discovery import GammaDiscovery, GammaResolution, parse_instance
from demo_v2.persistence.repository import instance_model
from demo_v2.domain.models import market_definitions
from demo_v2.activity import ActivityWatch
from test_public_pipeline import event_for, NOW

V1 = [str((1 << 200) + (1 << 40) + i) for i in (2, 3)]
V2 = [str((1 << 200) + i) for i in (2, 3)]


def raw(version="v2"):
    return {"version": version, "outcomes": '["Down","Up"]',
            "positionIds": V2, "clobTokenIds": json.dumps(V1)}


@pytest.mark.parametrize("version,ids", [("v1", V1), ("v2", V2)])
def test_declared_version_selects_only_its_field_and_maps_by_label(version, ids):
    assert market_identity(raw(version)) == (version, ids[1], ids[0])
    x = raw(version)
    x["positionIds" if version == "v1" else "clobTokenIds"] = "broken-unused-field"
    assert market_identity(x) == (version, ids[1], ids[0])


@pytest.mark.parametrize("version,field", [("v1", "clobTokenIds"), ("v2", "positionIds")])
def test_no_fallback_even_when_other_field_is_valid(version, field):
    x = raw(version);del x[field]
    with pytest.raises(ProtocolError, match="MISSING_OUTCOME_IDS"):
        market_identity(x)


@pytest.mark.parametrize("version", ["v3", "unknown", "", 2, False])
def test_unknown_versions_have_explicit_code(version):
    with pytest.raises(ProtocolError, match="UNKNOWN_PROTOCOL_VERSION"):
        market_identity(raw(version))


@pytest.mark.parametrize("version,field,ids", [("v1", "clobTokenIds", V2), ("v2", "positionIds", V1)])
def test_declared_protocol_must_match_structural_id_domain(version, field, ids):
    x = raw(version);x[field] = ids
    with pytest.raises(ProtocolError, match="ASSET_PROTOCOL_MISMATCH"):
        market_identity(x)


@pytest.mark.parametrize("ids,code", [([V2[0]], "MISSING_OUTCOME_IDS"),
    ([V2[0], V2[0]], "IDENTICAL_OUTCOME_IDS"), ([V2[0], "0"+V2[0]], "IDENTICAL_OUTCOME_IDS"),
    ([V2[0], V1[1]], "ASSET_PROTOCOL_MISMATCH"), ([V2[0], "0"], "INVALID_ASSET_ID"),
    ([V2[0], str(1 << 256)], "INVALID_ASSET_ID"), ([V2[0], "-1"], "INVALID_ASSET_ID"),
    ([V2[0], "1.0"], "INVALID_ASSET_ID"), ([V2[0], 123], "INVALID_ASSET_ID"),
    ([V2[0], "0x123"], "INVALID_ASSET_ID"), ([V2[0], True], "INVALID_ASSET_ID")])
def test_invalid_outcome_ids_fail_closed(ids, code):
    x = raw();x["positionIds"] = ids
    with pytest.raises(ProtocolError, match=code):market_identity(x)


@pytest.mark.parametrize("bit", [40, 60, 103])
def test_mask_domain_boundaries(bit):
    assert asset_protocol(str(1 << bit)) == "v1"
    assert asset_protocol(str(1 << 104)) == "v2"
    assert V2_MASK == ((1 << 64)-1) << 40


@pytest.mark.parametrize("version,field,ids", [("v1", "clobTokenIds", V1), ("v2", "positionIds", V2)])
def test_missing_version_is_structurally_inferred(version, field, ids):
    x = {"outcomes": ["Up", "Down"], field: ids}
    assert market_identity(x) == (version, *ids)


def test_missing_version_does_not_choose_between_conflicting_fields():
    x = raw();del x["version"]
    with pytest.raises(ProtocolError, match="AMBIGUOUS_PROTOCOL_VERSION"):market_identity(x)
    x["clobTokenIds"] = json.dumps(V2)
    assert market_identity(x)[0] == "v2"
    del x["positionIds"]
    with pytest.raises(ProtocolError, match="MISSING_OUTCOME_IDS"):market_identity(x)


def instance_and_market(version="v2"):
    definition = market_definitions()[0]
    event = event_for(definition)
    event["markets"][0].update(raw(version))
    instance, metadata = parse_instance(event, definition, definition.key, NOW)
    return event, instance, metadata


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_version_roundtrips_through_metadata_and_restart(repository, version):
    _, instance, metadata = instance_and_market(version)
    repository.upsert_instance(instance, metadata)
    restored = instance_model(repository.instance(instance.instance_id))
    assert restored.protocol_version == version
    assert (restored.up_token_id, restored.down_token_id) == (instance.up_token_id, instance.down_token_id)
    assert json.loads(repository.instance(instance.instance_id)["metadata_json"])["protocol_version"] == version
    with pytest.raises(ValueError, match="immutable"):
        repository.upsert_instance(replace(instance, protocol_version="v1" if version=="v2" else "v2"))


def test_legacy_metadata_defaults_to_v1_without_writing_history(repository, market):
    row = repository.instance(market.instance_id)
    metadata = json.loads(row["metadata_json"]);metadata.pop("protocol_version")
    row["metadata_json"] = json.dumps(metadata)
    assert instance_model(row).protocol_version == "v1"


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_official_resolution_uses_protocol_status_and_saved_winner(version):
    event, instance, _ = instance_and_market(version)
    m = event["markets"][0]
    m.update(closed=True, outcomePrices='["0","1"]')
    field = "resolutionStatus" if version == "v2" else "umaResolutionStatus"
    other = "umaResolutionStatus" if version == "v2" else "resolutionStatus"
    m[other] = "resolved"
    class HTTP:
        async def get(self, path):return m
    resolver = GammaResolution(HTTP(), clock=lambda:NOW)
    assert asyncio.run(resolver.resolve(instance)) is None
    m[field] = "resolved"
    assert asyncio.run(resolver.resolve(instance)).winner_token_id == instance.up_token_id
    m['closed'] = False
    assert asyncio.run(resolver.resolve(instance)) is None
    m['closed'] = True;m['outcomePrices'] = '["1","1"]'
    assert asyncio.run(resolver.resolve(instance)) is None
    m['outcomePrices'] = '["0","1"]'
    with pytest.raises(ProtocolError, match="RESOLUTION_IDENTITY_MISMATCH"):
        asyncio.run(resolver.resolve(replace(instance, up_token_id=str((1 << 201)+5))))


@pytest.mark.parametrize("version,field,ids,expected", [("v3", "positionIds", V2, "UNKNOWN_PROTOCOL_VERSION"),
    ("v2", "positionIds", V1, "ASSET_PROTOCOL_MISMATCH")])
def test_discovery_preserves_identity_error_instead_of_no_market(version, field, ids, expected):
    definition=market_definitions()[0];event=event_for(definition)
    event["markets"][0].update(raw(version));event["markets"][0][field]=ids
    class HTTP:
        async def get(self, path, params):
            if path == '/series':return [{"id":definition.key,"slug":"btc-up-or-down-5m","recurrence":"5m"}]
            return [event]
    discovery=GammaDiscovery(HTTP(),clock=lambda:NOW)
    assert asyncio.run(discovery.discover([definition])) == []
    assert discovery.issues[definition.key] == expected


def test_discovery_distinguishes_network_and_empty_response():
    d=market_definitions()[0]
    class HTTP:
        fail=True
        async def get(self,path,params):
            if path=='/series':return [{"id":d.key,"slug":"btc-up-or-down-5m","recurrence":"5m"}]
            if self.fail:raise httpx.ConnectError('fake')
            return []
    h=HTTP();discovery=GammaDiscovery(h,clock=lambda:NOW)
    asyncio.run(discovery.discover([d]));assert discovery.issues[d.key]=='DISCOVERY_NETWORK_ERROR'
    h.fail=False
    asyncio.run(discovery.discover([d]));assert discovery.issues[d.key]=='CURRENT_INSTANCE_UNAVAILABLE'


def test_activity_alerts_count_observed_time_only_and_reset_after_entry():
    w=ActivityWatch(missing_seconds=3,idle_seconds=4)
    for t in range(4):w.sample(t,{'r'},set(),False)
    assert w.missing and not w.idle_rules
    w.sample(1000,{'r'},{'r'},True)
    assert not w.missing and w.idle['r']==1  # no downtime accumulation
    for t in range(1001,1004):w.sample(t,{'r'},{'r'},True)
    assert w.idle_rules==('r',)
    w.entered('r');w.sample(1004,{'r'},set(),True)
    assert not w.idle_rules and w.idle['r']==0
    w.sample(1005,set(),set(),False)
    assert not w.idle and not w.missing


def test_activity_accumulates_only_eligible_seconds_across_market_rollover():
    w=ActivityWatch(idle_seconds=3)
    for t,eligible in enumerate([{'r'},{'r'},set(),{'r'},{'r'}]):
        w.sample(t,{'r'},eligible,True)
    assert w.idle['r']==3 and w.idle_rules==('r',)


def test_runtime_restart_loads_persisted_v2_identity_without_network(repository):
    from test_runtime import runtime
    _, instance, metadata=instance_and_market()
    repository.upsert_instance(instance,metadata)
    worker=runtime(repository);worker.clock=lambda:NOW
    async def run():
        await worker.start()
        try:
            restored=worker.instances[instance.instance_id]
            assert restored.protocol_version=='v2'
            assert restored.up_token_id==instance.up_token_id and restored.down_token_id==instance.down_token_id
        finally:await worker.close()
    asyncio.run(run())


def test_resolution_identity_error_never_closes_position(repository):
    from datetime import timedelta
    from demo_v2.domain.models import MarketObservation
    from demo_v2.domain.trading import RuleSpec
    from demo_v2.providers.contracts import Providers
    from test_runtime import runtime
    from conftest import amounts
    from decimal import Decimal
    event,instance,metadata=instance_and_market()
    repository.upsert_instance(instance,metadata)
    rule=repository.create_rule(RuleSpec(name='V2 test',markets=(instance.definition.key,),entry_trigger='0.74',gross_shares='5'))
    obs=MarketObservation(instance.instance_id,instance.up_token_id,1,1,NOW,NOW,'fake',Decimal('0.73'),Decimal('0.74'))
    position=repository.open_position(rule_id=rule['id'],version_id=rule['current_version_id'],observation=obs,
        amounts=amounts(),fee_evidence={'source':'fake','state':'VALID'},provenance={},idempotency_key='v2-test')
    m=event['markets'][0];m.update(closed=True,resolutionStatus='resolved',outcomePrices='["0","1"]',
                                 positionIds=[str((1 << 201)+2),str((1 << 201)+3)])
    class HTTP:
        async def get(self,path):return m
    worker=runtime(repository,Providers(resolution=GammaResolution(HTTP(),clock=lambda:NOW)))
    worker.clock=lambda:instance.ends_at+timedelta(seconds=1)
    worker.instances[instance.instance_id]=instance
    worker.owner.projection['positions']=[position]
    asyncio.run(worker.resolution_once())
    assert repository.positions(status='OPEN')[0]['id']==position['id']
    assert next(c for c in worker.health.snapshot().components if c.component=='resolution_provider').reason=='RESOLUTION_IDENTITY_MISMATCH'


def test_resolution_matches_normalized_labels_without_flipping_winner():
    event,instance,_=instance_and_market()
    m=event['markets'][0];m.update(outcomes='[" DOWN "," UP "]',closed=True,resolutionStatus='resolved',outcomePrices='["0","1"]')
    class HTTP:
        async def get(self,path):return m
    evidence=asyncio.run(GammaResolution(HTTP(),clock=lambda:NOW).resolve(instance))
    assert evidence.winner_token_id==instance.up_token_id
