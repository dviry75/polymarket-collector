"""Storage/cgroup faults use controlled metadata, never mount real user disks."""
import asyncio
from dataclasses import replace
from datetime import datetime,timezone,timedelta
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from demo_v2.research.storage import StorageFence,VolumeIdentity
from demo_v2.research.recorder import RecorderConfig,MarketRecorder,ResearchStore,MARKER
from demo_v2.resources import ResourceMonitor


@pytest.fixture
def volume(tmp_path):
    mount=tmp_path/'volume';mount.mkdir()
    root=mount/'data';root.mkdir()
    protected=tmp_path/'financial';protected.mkdir()
    identity=VolumeIdentity(mount,123456,str(uuid4()))
    (root/'.demo-market-research').write_text(MARKER)
    (root/'.demo-research-volume-id').write_text(identity.volume_id+'\n')
    info=tmp_path/'mountinfo'
    info.write_text(f'40 1 8:16 / {mount} rw - ext4 /dev/vdb rw\n')
    config=RecorderConfig(enabled=True,root=root,protected_dir=protected,volume=identity,storage_approved=True,free_floor_bytes=0)
    def stat(path): return SimpleNamespace(st_dev=os.makedev(8,0 if Path(path)==protected else 16))
    def statvfs(path): return SimpleNamespace(f_fsid=123456,f_flag=0)
    return config,info,stat,statvfs


def test_valid_private_mount_and_replacement_requires_review(volume):
    config,info,stat,statvfs=volume
    fence=StorageFence(config,mountinfo=info,stat=stat,statvfs=statvfs)
    fence.check()
    info.write_text(info.read_text().replace('40 1','41 1'))
    with pytest.raises(OSError,match='MOUNT_REPLACED'):fence.check()


@pytest.mark.parametrize('failure',['absent','wrong_fsid','root_fallback','readonly','wrong_type','marker','financial','permissions'])
def test_mount_faults_fail_closed(volume,failure):
    config,info,stat,statvfs=volume
    if failure=='absent': info.write_text('')
    if failure=='wrong_fsid':statvfs=lambda path:SimpleNamespace(f_fsid=999,f_flag=0)
    if failure=='root_fallback':stat=lambda path:SimpleNamespace(st_dev=os.makedev(8,0))
    if failure=='readonly':statvfs=lambda path:SimpleNamespace(f_fsid=123456,f_flag=os.ST_RDONLY)
    if failure=='wrong_type':info.write_text(info.read_text().replace('ext4','ntfs3'))
    if failure=='marker':(config.root/'.demo-research-volume-id').write_text(str(uuid4())+'\n')
    if failure=='financial':stat=lambda path:SimpleNamespace(st_dev=os.makedev(8,16))
    if failure=='permissions':statvfs=lambda path:(_ for _ in ()).throw(PermissionError('FAKE_DENIED'))
    with pytest.raises((OSError,PermissionError)):
        StorageFence(config,mountinfo=info,stat=stat,statvfs=statvfs).check()
    assert sorted(path.name for path in config.root.iterdir())==['.demo-market-research','.demo-research-volume-id']


def test_storage_fence_checked_before_any_sqlite_or_lock_file(volume,monkeypatch):
    config,info,stat,statvfs=volume
    info.write_text('')
    monkeypatch.setattr('demo_v2.research.recorder.StorageFence',lambda cfg:StorageFence(cfg,mountinfo=info,stat=stat,statvfs=statvfs))
    with pytest.raises(OSError,match='MOUNT_ABSENT'):ResearchStore(config)
    assert not (config.root/'research.sqlite3').exists()
    assert not (config.root/'.writer.lock').exists()


def test_unplug_after_successful_start_stops_without_fallback(volume,monkeypatch):
    config,info,stat,statvfs=volume
    config=replace(config,require_cgroup=False)
    monkeypatch.setattr('demo_v2.research.recorder.StorageFence',lambda cfg:StorageFence(cfg,mountinfo=info,stat=stat,statvfs=statvfs))
    recorder=MarketRecorder(config)
    async def run():
        await recorder.start()
        assert recorder.active
        info.write_text('') # isolated mount disappearance; no real unmount
        recorder.tick(None,[])
        for _ in range(100):
            if not recorder.active:break
            await asyncio.sleep(.01)
        assert not recorder.active and 'MOUNT_ABSENT' in recorder.reason
        await recorder.start() # no auto restart after stop
        assert not recorder.active
        await recorder.close()
    asyncio.run(run())
    with __import__('sqlite3').connect(config.root/'research.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM snapshots').fetchone()[0]==0


def test_cgroup_monitor_includes_cache_child_usage_and_event_deltas(tmp_path):
    proc=tmp_path/'proc';(proc/'self').mkdir(parents=True)
    cg=tmp_path/'cgroup'/'system.slice'/'demo.service';cg.mkdir(parents=True)
    (proc/'self/cgroup').write_text('0::/system.slice/demo.service\n')
    for name,value in [('memory.current','390000000'),('memory.high','402653184'),('memory.max','536870912'),('memory.events','high 4\noom 0\n')]:
        (cg/name).write_text(value)
    monitor=ResourceMonitor(tmp_path,proc_root=proc,cgroup_root=tmp_path/'cgroup')
    first=monitor._cgroup()
    assert first['memory_current_bytes']==390000000
    assert first['memory_high_bytes']==402653184
    assert first['memory_events_delta']=={}
    (cg/'memory.events').write_text('high 7\noom 1\n')
    second=monitor._cgroup()
    assert second['memory_events_delta']=={'high':3,'oom':1}
    (cg/'memory.high').write_text('max')
    assert monitor._cgroup()['memory_high_bytes'] is None


def telemetry(current=300*1024*1024,delta=None):
    return dict(sampled_at=datetime.now(timezone.utc),host=dict(cpu_percent=10,ram_percent=40),process=dict(rss_bytes=100*1024*1024),
        cgroup=dict(state='AVAILABLE',memory_current_bytes=current,memory_high_bytes=384*1024*1024,memory_max_bytes=512*1024*1024,memory_events_delta=delta or {}))


@pytest.mark.parametrize('mode',['headroom','event','unavailable'])
def test_cgroup_admission_stops_before_files_or_subscriptions(volume,mode):
    config,*_=volume
    recorder=MarketRecorder(config)
    sample=telemetry(current=375*1024*1024 if mode=='headroom' else 300*1024*1024,
                     delta={'high':1} if mode=='event' else {})
    if mode=='unavailable':sample['cgroup']={'state':'UNAVAILABLE'}
    recorder.resource_snapshot=lambda:sample
    asyncio.run(recorder.start())
    assert not recorder.active and recorder.thread is None
    assert recorder.reason.startswith('RESOURCE_ADMISSION:CGROUP_')
    assert not (config.root/'research.sqlite3').exists()


def test_stalled_writer_stops_sampling_without_waiting_for_disk(volume):
    config,*_=volume
    clock=[0.]
    recorder=MarketRecorder(replace(config,require_cgroup=False),monotonic=lambda:clock[0],io_clock=lambda:clock[0])
    recorder.active=True;recorder.started=recorder.deadline=recorder.last_progress=0
    recorder.thread=object() # the watchdog never calls or waits on the disk thread
    clock[0]=3
    recorder.tick(None,[])
    assert recorder.reason=='WRITER_STALLED'
    assert recorder.metrics['missed_cycles']==1
    assert recorder.queue.empty()


def test_real_decision_owner_continues_during_blocked_research_write(repository,market,tmp_path,monkeypatch):
    """Real spawned DEMO owner + FIFO, fake public book, deliberately stuck disk."""
    import threading,time
    from demo_v2.config import DemoConfig
    from demo_v2.health import HealthRegistry
    from demo_v2.providers.contracts import Providers
    from demo_v2.providers.market_ws import PublicMarketWS
    from demo_v2.runtime import DemoRuntime
    from demo_v2.streams import DecisionStream,TelemetryBuffer
    release=threading.Event()
    entered=threading.Event()
    original=ResearchStore.write
    def blocked(store,rows,metrics,gaps):
        if rows:
            entered.set()
            release.wait(6)
        return original(store,rows,metrics,gaps)
    monkeypatch.setattr(ResearchStore,'write',blocked)
    root=tmp_path/'research';root.mkdir();(root/'.demo-market-research').write_text(MARKER)
    research=RecorderConfig(enabled=True,root=root,storage_approved=True,require_volume=False,require_cgroup=False,free_floor_bytes=0)
    decisions=DecisionStream(capacity=1024)
    telemetry_buffer=TelemetryBuffer()
    socket=PublicMarketWS(decisions,telemetry_buffer,generation_factory=lambda:1)
    class Discovery:
        metadata={};issues={}
        async def discover(self,definitions):return [market]
    class Data(PublicMarketWS):
        async def run(self):await self._stop.wait()
    socket=Data(decisions,telemetry_buffer,generation_factory=lambda:1)
    config=DemoConfig(data_dir=repository.database.config.data_dir,research=research,recovery_stability_seconds=0)
    runtime=DemoRuntime(config,repository,HealthRegistry(),decisions,telemetry_buffer,
                        Providers(discovery=Discovery(),market_data=socket))
    async def run():
        await runtime.start()
        try:
            await runtime.discover_once()
            for _ in range(100):
                if runtime.recorder.active:break
                await asyncio.sleep(.01)
            await runtime.demand_once()
            generation=await runtime.command('next_generation')
            socket.begin_generation(generation)
            emitted=0
            for index in range(250):
                now=datetime.now(timezone.utc)
                for token in (market.up_token_id,market.down_token_id):
                    emitted+=len(socket.process_message(dict(event_type='book',asset_id=token,
                        market=market.condition_id,timestamp=str(int(now.timestamp()*1000)),
                        bids=[{'price':'0.4','size':str(index+1)}],asks=[{'price':'0.6','size':'10'}])))
                await asyncio.sleep(.004)
            for _ in range(300):
                if entered.is_set() and not runtime.recorder.active and decisions._queue.empty():break
                await asyncio.sleep(.01)
            assert entered.is_set()
            assert runtime.recorder.reason=='WRITER_STALLED'
            assert runtime.owner.alive
            assert emitted==500
            assert decisions.delivered==500
            assert not decisions.rejected and not decisions._queue.qsize()
            # A real IPC command still succeeds while the research writer waits.
            assert await runtime.command('next_generation')>generation
            assert repository.positions()==[]
        finally:
            release.set()
            await runtime.close()
    asyncio.run(run())


def test_pilot_quality_report_reads_only_existing_db(volume):
    from demo_v2.research.pilot_report import PilotReport
    config,*_=volume
    config=replace(config,require_volume=False,require_cgroup=False)
    store=ResearchStore(config)
    meta=dict(instance_id='test',asset='BTC',timeframe='5m',up_token_id='up',down_token_id='down')
    valid=dict(state='READY');empty=dict(state='EMPTY')
    store.write([(meta,10,'UTC',valid,empty),(meta,12,'UTC',dict(state='STALE'),valid)],{},[('CLOCK_GAP',1,1)])
    store.close('STOPPED',{})
    before=(config.root/'research.sqlite3').read_bytes()
    report=PilotReport(config.root)
    family=list(report.families())[0]
    assert family['paired_seconds']==2 and family['missing_seconds_inside_observed_span']==1
    assert family['up_ready_fraction']==.5 and family['down_ready_fraction']==.5
    assert family['down_valid_fraction']==1 and family['down_empty_samples']==1
    assert len(list(report.tokens()))==2
    assert list(report.gaps())[0]['reason']=='CLOCK_GAP'
    assert list(report.runs())[0]['status']=='STOPPED'
    assert before==(config.root/'research.sqlite3').read_bytes()
    with pytest.raises(__import__('sqlite3').OperationalError):list(PilotReport(config.root/'absent').families())
    assert not (config.root/'absent').exists()


def test_bounded_family_coverage_and_observed_recovery(volume,market):
    from test_market_recorder import manual_recorder,load
    config,*_=volume
    config=replace(config,require_volume=False,require_cgroup=False)
    recorder,mono,wall,socket=manual_recorder(config,market)
    socket.clock=lambda:wall[0]
    socket.decisions._clock=lambda:wall[0]
    load(socket,market,wall[0])
    recorder.tick(socket,[market])
    mono[0]=1;wall[0]+=timedelta(seconds=1);socket.status='DISCONNECTED'
    recorder.tick(socket,[market])
    mono[0]=2;wall[0]+=timedelta(seconds=1);socket.begin_generation(2)
    socket.reconnects=1
    load(socket,market,wall[0])
    recorder.tick(socket,[market])
    assert recorder.metrics['observed_disconnects']==1
    assert recorder.metrics['provider_reconnects']==1
    assert recorder.metrics['recovery_max_seconds']==1
    assert recorder.counters()['family_sampled_seconds']=={'ETH-1h':3}
    assert len(recorder._connections)==1


@pytest.mark.parametrize('pressure',['headroom','event'])
def test_cgroup_pressure_stops_active_recorder_immediately(volume,market,pressure):
    config,*_=volume
    mono=[0.]
    recorder=MarketRecorder(config,monotonic=lambda:mono[0])
    recorder.active=True;recorder.started=recorder.deadline=0
    recorder.resource_snapshot=lambda:telemetry(current=375*1024*1024 if pressure=='headroom' else 300*1024*1024,
                                               delta={'high':1} if pressure=='event' else {})
    recorder.tick(None,[market])
    assert not recorder.active
    assert recorder.reason.startswith('RESOURCE_PRESSURE:CGROUP_')
    assert recorder.metrics['missed_samples']==1
    assert recorder.thread is None and recorder.queue.empty()


def test_missing_production_volume_is_research_fault_not_fallback(volume):
    config,*_=volume
    # The environment path cannot opt out of production storage/cgroup guards.
    config=RecorderConfig.from_env(dict(DEMO_RESEARCH_ENABLED='true',DEMO_RESEARCH_STORAGE_APPROVED='true',
        DEMO_RESEARCH_DIR=str(config.root),DEMO_RESEARCH_REQUIRE_VOLUME='false',DEMO_RESEARCH_REQUIRE_CGROUP='false'))
    assert config.require_volume and config.require_cgroup
    recorder=MarketRecorder(config)
    recorder.resource_snapshot=telemetry
    async def run():
        await recorder.start()
        assert not recorder.active and 'VOLUME_NOT_CONFIGURED' in recorder.reason
        assert not (config.root/'research.sqlite3').exists()
        assert not (config.root/'.writer.lock').exists()
        await recorder.close()
    asyncio.run(run())
