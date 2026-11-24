import asyncio
from dataclasses import replace
from datetime import datetime,timedelta,timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from demo_v2.config import DemoConfig
from demo_v2.domain.models import Asset,Timeframe,market_definitions,OfficialResolution
from demo_v2.providers.market_ws import PublicMarketWS
from demo_v2.research.recorder import (RecorderConfig,MarketRecorder,ResearchStore,capture,targets,MARKER,RESERVE)
from demo_v2.streams import DecisionStream,TelemetryBuffer


@pytest.fixture
def config(tmp_path):
    root=tmp_path/'research'
    root.mkdir()
    (root/'.demo-market-research').write_text(MARKER)
    return RecorderConfig(enabled=True,root=root,storage_approved=True,free_floor_bytes=0,require_volume=False,require_cgroup=False)


def ws(market, now):
    socket=PublicMarketWS(DecisionStream(clock=lambda:now),TelemetryBuffer(),generation_factory=lambda:1,clock=lambda:now)
    asyncio.run(socket.set_subscriptions([market]))
    socket.begin_generation(1)
    return socket


def load(socket,market,now,empty=False):
    for token in (market.up_token_id,market.down_token_id):
        socket.process_message(dict(event_type='book',asset_id=token,market=market.condition_id,
            timestamp=str(int(now.timestamp()*1000)),
            bids=[] if empty else [{'price':'0.400000000000000001','size':'12.123456789012345678'}],
            asks=[] if empty else [{'price':'0.6','size':'99.00000001'}]))


def test_selection_pairs_and_coherent_decimals(market):
    now=datetime.now(timezone.utc)
    all_markets=[replace(market,instance_id=d.key,definition=d,up_token_id=d.key+'u',down_token_id=d.key+'d') for d in market_definitions()]
    assert len(targets(all_markets,now))==6
    assert {i.definition.asset for i in targets(all_markets,now)}=={Asset.BTC,Asset.ETH}
    assert targets([replace(market,verified=False)],now)==()
    assert targets([market,replace(market,instance_id='ambiguous')],now)==()
    socket=ws(market,now)
    load(socket,market,now)
    rows=capture(socket,[market],now)
    assert len(rows)==1
    for token in rows[0][3:]:
        assert token['state']=='READY'
        assert token['bid']=='0.400000000000000001'
        assert token['bid_quantity']=='12.123456789012345678'
        assert token['ask_quantity']=='99.00000001'
    # A depth quantity update at the same best price is visible without adding
    # quantities to decision observations.
    book=socket.books.books[market.up_token_id]
    book.bids[book.best_bid]=Decimal('2.00001')
    assert capture(socket,[market],now)[0][3]['bid_quantity']=='2.00001'


def test_quality_reconnect_empty_and_independent_source_times(market):
    now=datetime.now(timezone.utc)
    socket=ws(market,now)
    assert capture(socket,[market],now)[0][3]['state']=='AWAITING_SNAPSHOT'
    load(socket,market,now,empty=True)
    row=capture(socket,[market],now)[0]
    assert row[3]['state']=='EMPTY' and row[3]['bid'] is None
    assert capture(socket,[market],now+timedelta(seconds=6))[0][3]['state']=='STALE'
    socket.status='DISCONNECTED'
    assert capture(socket,[market],now)[0][3]['state']=='AWAITING_SNAPSHOT'
    socket.begin_generation(2)
    assert capture(socket,[market],now)[0][3]['bid'] is None
    load(socket,market,now)
    socket.books.books[market.down_token_id].last_exchange_timestamp_ms-=500
    row=capture(socket,[market],now)[0]
    assert row[3]['exchange_ms']-row[4]['exchange_ms']==500
    assert row[3]['generation']==2
    socket.token_map={}
    assert capture(socket,[market],now)[0][3]['state']=='NOT_LISTENING'


def test_stale_depth_not_refreshed_by_advertised_quote(market):
    now=datetime.now(timezone.utc)
    socket=ws(market,now)
    load(socket,market,now)
    book=socket.books.books[market.up_token_id]
    book.last_exchange_timestamp_ms-=6000
    book.advertised_timestamp_ms=int(now.timestamp()*1000)
    assert capture(socket,[market],now)[0][3]['state']=='STALE'


def test_catalog_rollover_midnight_restart_duplicates_and_backup(config,market):
    config=replace(config,pilot=False) # continuous recovery; pilots require explicit rearm
    midnight=datetime(2026,11,22,tzinfo=timezone.utc)
    market=replace(market,starts_at=midnight-timedelta(minutes=30),ends_at=midnight+timedelta(minutes=30))
    socket=ws(market,midnight)
    load(socket,market,midnight)
    store=ResearchStore(config)
    for at in (midnight-timedelta(seconds=1),midnight):
        rows=capture(socket,[market],at)
        assert store.write(rows,{},[])==1
        assert store.write(rows,{},[])==0
    old=store.run_id
    # Simulate abrupt restart: connection closes without terminal run update.
    store.db.close()
    store._lock.close()  # emulate process termination releasing OS ownership
    store=ResearchStore(config)
    assert store.db.execute('SELECT status FROM runs WHERE id=?',(old,)).fetchone()[0]=='INTERRUPTED'
    assert store.write(capture(socket,[market],midnight),{},[])==0
    next_market=replace(market,instance_id='next-market',starts_at=market.ends_at,ends_at=market.ends_at+timedelta(hours=1))
    assert len(capture(socket,[market,next_market],market.ends_at))==1
    assert store.write(capture(socket,[market,next_market],market.ends_at),{},[])==1
    assert store.db.execute('SELECT count(*) FROM catalog').fetchone()[0]==2
    evidence=OfficialResolution(market.instance_id,market.up_token_id,midnight,'GAMMA_PUBLIC_CLOSED_UMA_RESOLVED')
    assert store.link_resolution(evidence)
    with pytest.raises(ValueError,match='Conflicting'):
        store.link_resolution(replace(evidence,winner_token_id=market.down_token_id))
    with pytest.raises(ValueError):
        store.link_resolution(replace(evidence,winner_token_id='wrong'))
    with pytest.raises(OSError,match='STOP_RECORDER'):
        ResearchStore.backup(config,config.root/'consistent-backup.sqlite3')
    # Hold a read snapshot so WAL remains present after the writer closes.
    reader=sqlite3.connect(config.root/'research.sqlite3')
    reader.execute('BEGIN')
    reader.execute('SELECT count(*) FROM snapshots').fetchone()
    store.write(capture(socket,[next_market],next_market.starts_at+timedelta(seconds=1)),{},[])
    store.close('STOPPED',{})
    assert (config.root/'research.sqlite3-wal').stat().st_size>0
    ResearchStore.backup(config,config.root/'consistent-backup.sqlite3')
    with sqlite3.connect(config.root/'consistent-backup.sqlite3') as copy:
        assert copy.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert copy.execute('SELECT count(*) FROM snapshots').fetchone()[0]==4
    reader.close()
    history=list(ResearchStore.history(config.root,market.instance_id))
    assert [r['second'] for r in history]==[int(midnight.timestamp())-1,int(midnight.timestamp())]
    assert json.loads(sqlite3.connect(config.root/'research.sqlite3').execute('SELECT resolution FROM catalog WHERE instance_id=?',(market.instance_id,)).fetchone()[0])['winner_token_id']==market.up_token_id


def manual_recorder(config,market):
    now=datetime.now(timezone.utc)
    mono=[0.]
    wall=[now]
    recorder=MarketRecorder(config,clock=lambda:wall[0],monotonic=lambda:mono[0])
    recorder.active=True
    recorder.started=recorder.deadline=0.
    return recorder,mono,wall,ws(market,now)


def test_monotonic_skips_duplicate_and_queue_bound(config,market):
    recorder,mono,wall,socket=manual_recorder(config,market)
    recorder.tick(socket,[market])
    mono[0]=4.2
    wall[0]+=timedelta(seconds=4)
    recorder.tick(socket,[market])
    assert recorder.metrics['missed_cycles']==3
    assert recorder.metrics['missed_samples']==3
    assert recorder.queue.qsize()==2
    mono[0]=5.1
    recorder.tick(socket,[market])
    assert recorder.metrics['missed_cycles']==4
    assert recorder.queue.qsize()==2
    for _ in range(7):
        mono[0]+=1
        wall[0]+=timedelta(seconds=1)
        recorder.tick(socket,[market])
    assert recorder.queue.qsize()==8
    assert not recorder.active and recorder.reason=='QUEUE_FULL'
    assert recorder.metrics['missed_samples']==5


def test_overload_and_pilot_limits(config,market):
    recorder,mono,wall,socket=manual_recorder(config,market)
    for _ in range(3):
        mono[0]+=3
        wall[0]+=timedelta(seconds=3)
        recorder.tick(socket,[market])
    assert recorder.reason=='SAMPLER_OVERLOAD'
    recorder,mono,wall,socket=manual_recorder(config,market)
    mono[0]=86400
    recorder.tick(socket,[market])
    assert recorder.reason=='PILOT_DURATION'


def test_disk_guards_foreign_db_and_aliases(config,tmp_path):
    with pytest.raises(OSError,match='DISK_SAFETY_FLOOR'):
        ResearchStore(replace(config,free_floor_bytes=10**18))
    (config.root/'space-reservation').write_bytes(b'0'*(RESERVE+1))
    with pytest.raises(OSError,match='RESEARCH_BUDGET_RESERVE'):
        ResearchStore(replace(config,budget_bytes=RESERVE+100))
    (config.root/'alias').symlink_to(tmp_path/'other')
    with pytest.raises(ValueError,match='aliases'):
        ResearchStore(config)


def test_off_no_files_and_configuration_isolation(tmp_path):
    root=tmp_path/'absent'
    recorder=MarketRecorder(RecorderConfig(root=root))
    async def run():
        await recorder.start()
        await recorder.close()
    asyncio.run(run())
    assert not root.exists() and not recorder.thread and recorder.reason=='OFF'
    with pytest.raises(ValueError):
        RecorderConfig(enabled=True)
    with pytest.raises(ValueError):
        RecorderConfig(budget_bytes=250_000_000_000)
    with pytest.raises(ValueError):
        DemoConfig(data_dir=root,research=RecorderConfig(root=root/'research'))


def test_writer_failure_does_not_escape_and_shutdown_persists(config,market,monkeypatch):
    recorder=MarketRecorder(config)
    socket=ws(market,recorder.clock())
    async def run():
        await recorder.start()
        assert recorder.active
        monkeypatch.setattr(ResearchStore,'write',lambda *args: (_ for _ in ()).throw(OSError('DISK_FULL_FAKE')))
        recorder.tick(socket,[market])
        for _ in range(100):
            if not recorder.active:
                break
            await asyncio.sleep(.01)
        assert not recorder.active and 'DISK_FULL_FAKE' in recorder.reason
        assert recorder.metrics['missed_samples']==1
        await recorder.close()
    asyncio.run(run())


def test_writer_roundtrip_and_durable_gaps(config,market):
    recorder=MarketRecorder(config)
    socket=ws(market,recorder.clock())
    async def run():
        await recorder.start()
        recorder.gap('TEST_SKIP',2,12)
        recorder.tick(socket,[market])
        await recorder.close()
    asyncio.run(run())
    assert recorder.metrics['written_samples']==1
    with sqlite3.connect(config.root/'research.sqlite3') as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert db.execute("SELECT cycles,samples FROM gaps WHERE reason='TEST_SKIP'").fetchone()==(2,12)
        assert db.execute('SELECT stopped_at FROM runs').fetchone()[0]


def test_runtime_demand_union_and_off_preserves_positions(repository,market,config):
    from test_runtime import runtime
    from demo_v2.providers.contracts import Providers
    class Data:
        status='CONNECTED'
        token_map={}
        wanted=()
        async def set_subscriptions(self,instances): self.wanted=instances
        def token_ready(self,token): return True
    data=Data()
    worker=runtime(repository,Providers(market_data=data),research=config)
    worker.instances={market.instance_id:market}
    worker.current={market.definition.key:market.instance_id}
    worker.owner.projection.update(rules=[],positions=[],counts={})
    async def run():
        worker.recorder.active=True
        await worker.demand_once()
        assert data.wanted==(market,)
        worker.recorder.stop()
        await worker.demand_once()
        assert data.wanted==()
        worker.owner.projection['positions']=[dict(status='OPEN',instance_id=market.instance_id,token_id=market.up_token_id)]
        await worker.demand_once()
        assert data.wanted==(market,)
        # Rule demand for another asset is retained alongside research demand,
        # and remains after the recorder stops.
        from demo_v2.domain.trading import RuleSpec
        other=replace(market,instance_id='sol-rule-market',up_token_id='sol-up',down_token_id='sol-down',
            definition=next(d for d in market_definitions() if d.key=='SOL-1h'))
        worker.instances[other.instance_id]=other
        worker.current[other.definition.key]=other.instance_id
        worker.owner.projection['positions']=[]
        worker.owner.projection['rules']=[dict(id='rule',spec=RuleSpec(name='other asset',markets=('SOL-1h',),entry_trigger='0.74'))]
        worker.dependencies=lambda *args:True
        worker.recorder.active=True
        await worker.demand_once()
        assert {i.instance_id for i in data.wanted}=={market.instance_id,other.instance_id}
        worker.recorder.stop()
        await worker.demand_once()
        assert data.wanted==(other,)
    asyncio.run(run())


def test_storage_ownership_schema_and_budget_warnings(config):
    marker=config.root/'.demo-market-research'
    marker.write_text('foreign')
    with pytest.raises(ValueError,match='ownership'):
        ResearchStore(config)
    marker.write_text(MARKER)
    path=config.root/'research.sqlite3'
    sqlite3.connect(path).close()
    with pytest.raises(ValueError,match='foreign'):
        ResearchStore(config)
    path.unlink()  # disposable fake file, never production history
    store=ResearchStore(config)
    reserve=config.root/'budget-test'
    with reserve.open('wb') as file:
        file.truncate(145_000_000)
    store.guard()
    assert store.warning=='70_PERCENT'
    with reserve.open('wb') as file:
        file.truncate(175_000_000)
    store.guard()
    assert store.warning=='85_PERCENT'
    with reserve.open('wb') as file:
        file.truncate(199_000_000)
    with pytest.raises(OSError,match='BUDGET'):
        store.guard()
    store.db.close()
    with pytest.raises(ValueError):
        RecorderConfig(pilot=False,budget_bytes=250_000_000_001)
    assert RecorderConfig(pilot=False,budget_bytes=250_000_000_000).budget_bytes==250_000_000_000


def test_catalog_rejects_changed_identity(config,market):
    now=datetime.now(timezone.utc)
    socket=ws(market,now)
    store=ResearchStore(config)
    rows=capture(socket,[market],now)
    store.write(rows,{},[])
    changed=[(dict(rows[0][0],up_token_id='replacement'),*rows[0][1:])]
    with pytest.raises(ValueError,match='IDENTITY'):
        store.write(changed,{},[])
    assert store.db.execute('SELECT count(*) FROM snapshots').fetchone()[0]==1
    store.close('STOPPED',{})


def test_single_writer_and_pilot_restart_deadline(config,monkeypatch):
    from demo_v2.research import recorder as module
    now=[1_800_000_000.]
    monkeypatch.setattr(module.time,'time',lambda:now[0])
    store=ResearchStore(config)
    with pytest.raises(OSError,match='ALREADY_RUNNING'):
        ResearchStore(config)
    store.close('STOPPED',dict(run_elapsed_seconds=10))
    now[0]+=86401
    with pytest.raises(OSError,match='PILOT_WINDOW'):
        ResearchStore(config)
    now[0]-=86402
    with pytest.raises(OSError,match='CLOCK_BACKWARD'):
        ResearchStore(config)


def test_enabled_recording_never_changes_financial_database(config,repository,market):
    with repository.database.connect() as db:
        before=list(db.iterdump())
    recorder=MarketRecorder(config)
    socket=ws(market,datetime.now(timezone.utc))
    async def run():
        await recorder.start()
        recorder.tick(socket,[market])
        await recorder.close()
    asyncio.run(run())
    with repository.database.connect() as db:
        assert list(db.iterdump())==before
    assert recorder.metrics['written_samples']==1


def test_application_enabled_lifecycle_and_research_fault_is_noncritical(config,market,tmp_path):
    from demo_v2.app import create_app
    from demo_v2.providers.contracts import Providers
    from test_app_isolation import running_client
    socket=ws(market,datetime.now(timezone.utc))
    load(socket,market,socket.clock())
    app=create_app(DemoConfig(data_dir=tmp_path/'financial',research=config),providers=Providers(market_data=socket))
    app.state.database.migrate()
    app.state.repository.upsert_instance(market)
    async def run():
        async with running_client(app) as client:
            for _ in range(100):
                if app.state.runtime.recorder.metrics['written_samples']:
                    break
                await asyncio.sleep(.01)
            assert app.state.runtime.recorder.active
            assert app.state.runtime.recorder.metrics['written_samples']>=1
            assert app.state.runtime.owner.alive
            assert (await client.get('/health')).status_code==200
        assert not app.state.runtime.recorder.active
        assert not app.state.runtime.recorder.thread.is_alive()
        bad=replace(config,root=tmp_path/'not-provisioned')
        failed=create_app(DemoConfig(data_dir=tmp_path/'financial-2',research=bad))
        async with running_client(failed) as client:
            for _ in range(100):
                if failed.state.runtime.recorder.reason.startswith('RECORDER_FAILURE'):
                    break
                await asyncio.sleep(.01)
            assert not failed.state.runtime.recorder.active
            assert failed.state.runtime.owner.alive
            assert (await client.get('/health')).status_code==200
    asyncio.run(run())


def test_close_before_start_cannot_create_writer(config):
    recorder=MarketRecorder(config)
    async def run():
        await recorder.close()
        await recorder.start()
        assert recorder.thread is None
    asyncio.run(run())
    assert not (config.root/'research.sqlite3').exists()


@pytest.mark.parametrize('kind',['CPU','MEMORY','TELEMETRY_STALE'])
def test_sustained_cached_resource_pressure_stops_only_recorder(config,market,kind):
    recorder,mono,wall,socket=manual_recorder(config,market)
    def resource():
        return dict(sampled_at=wall[0]-timedelta(seconds=10 if kind=='TELEMETRY_STALE' else 0),
            host=dict(cpu_percent=95 if kind=='CPU' else 5,ram_percent=95 if kind=='MEMORY' else 20),
            process=dict(rss_bytes=100_000_000))
    recorder.resource_snapshot=resource
    for _ in range(3):
        recorder.tick(socket,[market])
        mono[0]+=1
        wall[0]+=timedelta(seconds=1)
    assert not recorder.active
    assert recorder.reason=='RESOURCE_PRESSURE:'+kind
    assert socket.status=='CONNECTED'
