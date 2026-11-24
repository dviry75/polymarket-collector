"""Disposable research/financial databases only; no production env/network."""
import asyncio
from dataclasses import replace
from datetime import datetime,timezone,timedelta
import csv
import io
import json
import sqlite3
import threading
import time

import pytest
from fastapi import HTTPException

from demo_v2.app import create_app
from demo_v2.research.recorder import RecorderConfig,ResearchStore,MarketRecorder,MARKER,capture
from demo_v2.research.queries import ResearchQuery,ResearchUnavailable
from demo_v2.research.api import ResearchReads
from test_api import app_for,login,PREFIX
from test_app_isolation import running_client
from test_market_recorder import config,ws,load,manual_recorder


def seed(config,market,count=9,skip=(3,),start=1700000000):
    market=replace(market,starts_at=datetime.fromtimestamp(start-10,timezone.utc),ends_at=datetime.fromtimestamp(start+100000,timezone.utc))
    now=datetime.fromtimestamp(start,timezone.utc)
    socket=ws(market,now);load(socket,market,now)
    store=ResearchStore(config)
    for i in range(count):
        if i in skip:continue
        load(socket,market,now+timedelta(seconds=i))
        rows=capture(socket,[market],now+timedelta(seconds=i))
        if i==1:rows[0][3]['state']='EMPTY';rows[0][3]['bid']=None
        if i==2:rows[0][4]['state']='STALE'
        store.write(rows,{},[])
    store.close('TEST_STOPPED',{})
    return market,start


def test_index_cursor_chart_quality_and_readonly(config,market):
    market,start=seed(config,market)
    query=ResearchQuery(config)
    with sqlite3.connect(config.root/'research.sqlite3') as db:before=list(db.iterdump())
    catalog=query.catalog(market.definition.asset.value,'1h',start,start+99)
    assert catalog['items'][0]['instance_id']==market.instance_id
    assert catalog['items'][0]['samples']==8
    first=query.samples(market.instance_id,start,start+99,limit=3)
    second=query.samples(market.instance_id,start,start+99,after=first['next_cursor'],limit=3)
    assert [r['second'] for r in first['items']+second['items']]==[start+i for i in (0,1,2,4,5,6)]
    assert first['items'][0]['up']['bid']=='0.400000000000000001'
    assert query.samples(market.instance_id,start+2,start+4)['items'][0]['second']==start+2
    raw=query.chart(market.instance_id,start,start+8,100)
    assert raw['bucket_seconds']==1 and len(raw['items'])==8
    down=query.chart(market.instance_id,start,start+8,2)
    assert len(down['items'])==2 and down['items'][0]['gap_within_bucket']
    stats=query.quality(market.instance_id,start,start+8)
    assert stats['missing_seconds']==1 and stats['empty_percent']==6.25 and stats['stale_percent']>0
    assert stats['coverage_basis']=='OBSERVED_SPAN_ONLY'
    assert all(f['coverage_percent'] is None for f in query.summary()['families'])
    with sqlite3.connect(config.root/'research.sqlite3') as db:assert list(db.iterdump())==before


def test_authenticated_routes_limits_and_csv(config,market,tmp_path):
    market,start=seed(config,market)
    original=app_for(tmp_path)
    app=create_app(replace(original.state.config,research=replace(config,enabled=False)))
    app.state.runtime.recorder.resource_pressure=lambda:''
    async def run():
        async with running_client(app) as client:
            for route in ('status','markets','snapshots','chart','quality','export.csv'):
                assert (await client.get(PREFIX+'/research/'+route)).status_code==401
            await login(client)
            q=dict(instance=market.instance_id,start=start,end=start+8)
            assert (await client.get(PREFIX+'/research/status')).json()['state']=='OFF'
            response=await client.get(PREFIX+'/research/snapshots',params=dict(q,limit=2))
            assert response.status_code==200 and len(response.json()['items'])==2
            assert (await client.get(PREFIX+'/research/snapshots',params=dict(q,limit=501))).status_code==422
            assert (await client.get(PREFIX+'/research/chart',params=dict(q,points=801))).status_code==422
            assert (await client.get(PREFIX+'/research/snapshots',params=dict(q,start=10**30,end=10**30+1))).status_code==422
            assert (await client.get(PREFIX+'/research/snapshots',params=dict(q,cursor=10**30))).status_code==422
            assert (await client.get(PREFIX+'/research/snapshots',params=dict(q,end=start+32*86400))).status_code==422
            assert (await client.get(PREFIX+'/research/markets',params=dict(start=start,end=start+8,asset='SOL',timeframe='1h'))).status_code==422
            assert (await client.get(PREFIX+'/research/markets',params=dict(start=start,end=start+8,asset='BTC',timeframe='1h',cursor='bad'))).status_code==422
            assert (await client.get(PREFIX+'/research/snapshots',params=dict(q,instance='../financial'))).status_code==422
            response=await client.get(PREFIX+'/research/export.csv',params=q)
            assert response.status_code==200
            rows=list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))
            assert len(rows)==8 and rows[0]['up_bid']=='0.400000000000000001'
            assert rows[1]['up_state']=='EMPTY' and rows[2]['down_state']=='STALE'
            assert 'attachment' in response.headers['content-disposition']
            assert (await client.get(PREFIX+'/research/export.csv',params=dict(q,end=start+86401))).status_code==422
            assert (await client.post(PREFIX+'/research/status')).status_code==405
    asyncio.run(run())


def test_default_off_no_research_files_and_empty(tmp_path):
    config=RecorderConfig(root=None,require_cgroup=False)
    assert ResearchQuery(config).summary()['saved_samples']==0
    assert ResearchQuery(config).samples('missing',0,100)['items']==[]
    root=tmp_path/'never-created'
    assert ResearchQuery(replace(config,root=root,require_volume=False)).config.root==root
    assert not root.exists()


def test_disconnected_alias_and_foreign_schema_fail_closed(config,market,tmp_path):
    seed(config,market)
    with pytest.raises(ResearchUnavailable):ResearchQuery(replace(config,require_volume=True)).summary()
    dbpath=config.root/'research.sqlite3'
    dbpath.rename(config.root/'moved.sqlite3')
    dbpath.symlink_to(config.root/'moved.sqlite3')
    with pytest.raises(ResearchUnavailable):ResearchQuery(config).summary()
    dbpath.unlink();dbpath.write_bytes(b'foreign database')
    with pytest.raises(ResearchUnavailable):ResearchQuery(config).summary()


def test_storage_failure_is_not_financial_fault(config,tmp_path):
    config=replace(config,enabled=False,require_volume=True)
    app=create_app(replace(app_for(tmp_path).state.config,research=config))
    app.state.runtime.recorder.resource_pressure=lambda:''
    async def run():
        async with running_client(app) as client:
            await login(client)
            status=(await client.get(PREFIX+'/research/status')).json()
            assert status['state']=='OFF' and status['durable']['read_error']
            response=await client.get(PREFIX+'/research/snapshots',params=dict(instance='x',start=0,end=99))
            assert response.status_code==503
            assert app.state.runtime.database_ok and app.state.runtime.owner.alive
            assert (await client.get('/health')).status_code==200
    asyncio.run(run())


def test_one_reader_timeout_retains_slot_and_pressure(config):
    reads=ResearchReads(MarketRecorder(config))
    reads.recorder.resource_pressure=lambda:''
    gate=threading.Event()
    reads.query.summary=lambda:gate.wait(4)
    async def run():
        one=asyncio.create_task(reads.read('summary'))
        await asyncio.sleep(.02)
        with pytest.raises(HTTPException) as error:await reads.read('summary')
        assert error.value.status_code==429
        gate.set();await one
        reads.recorder.resource_pressure=lambda:'CGROUP_HEADROOM'
        with pytest.raises(HTTPException) as error:await reads.read('summary')
        assert error.value.status_code==503
    try:asyncio.run(run())
    finally:gate.set();reads.close()


def test_run_family_eligibility_rollover_and_no_false_coverage(config,market):
    recorder,mono,wall,socket=manual_recorder(config,market)
    store=ResearchStore(config)
    recorder.tick(socket,[market])
    kind,(rows,metrics,gaps)=recorder.queue.get_nowait()
    store.write(rows,metrics,gaps)
    family=market.definition.key
    summary=ResearchQuery(config).summary()
    entry=next(f for f in summary['families'] if f['family']==family)
    assert entry['coverage_percent']==100 and entry['audit']['eligible_seconds']==1
    other=next(f for f in summary['families'] if f['family']!=family)
    assert other['coverage_percent'] is None and other['audit']['unavailable_seconds']==1
    mono[0]+=3;wall[0]+=timedelta(seconds=3)
    recorder.tick(socket,[market])
    _,(rows,metrics,gaps)=recorder.queue.get_nowait();store.write(rows,metrics,gaps)
    entry=next(f for f in ResearchQuery(config).summary()['families'] if f['family']==family)
    assert entry['coverage_percent'] is None and entry['audit']['unknown_seconds']==2
    store.close('TEST_STOPPED',recorder.counters())


def test_concurrent_writer_and_reader_with_bounded_memory(config,market):
    config=__import__("dataclasses").replace(config,pilot=False) # explicit continuous storage fixture
    market,start=seed(config,market,count=100,skip=())
    errors=[];done=threading.Event()
    def writer():
        try:
            store=ResearchStore(config)
            socket=ws(market,datetime.fromtimestamp(start,timezone.utc))
            for i in range(100,180):store.write(capture(socket,[market],datetime.fromtimestamp(start+i,timezone.utc)),{},[])
            store.close('TEST_STOPPED',{})
        except Exception as exc:errors.append(exc)
        finally:done.set()
    thread=threading.Thread(target=writer);thread.start()
    query=ResearchQuery(config);reads=0
    while not done.is_set():
        page=query.samples(market.instance_id,start,start+1000,limit=10)
        assert len(page['items'])<=10
        reads+=1
    thread.join()
    assert not errors and reads>0
    assert query.summary()['saved_samples']==180


def test_large_range_indexed_caps_and_cursor_boundaries(config,market):
    import tracemalloc
    market,start=seed(config,market,count=1,skip=())
    path=config.root/'research.sqlite3'
    with sqlite3.connect(path) as db:
        at,up,down=db.execute('SELECT captured_at,up,down FROM snapshots').fetchone()
        db.executemany('INSERT INTO snapshots VALUES(?,?,?,?,?)',
            ((market.instance_id,start+i,at,up,down) for i in range(1,50000)))
        db.execute('UPDATE market_index SET last_second=?,samples=50000',(start+49999,))
        plan=str(db.execute('EXPLAIN QUERY PLAN SELECT second FROM snapshots WHERE instance_id=? AND second BETWEEN ? AND ? ORDER BY second LIMIT 501',(market.instance_id,start,start+49999)).fetchall())
        assert 'PRIMARY KEY' in plan and 'SCAN snapshots' not in plan
    query=ResearchQuery(config)
    tracemalloc.start()
    page=query.samples(market.instance_id,start,start+49999,limit=500)
    chart=query.chart(market.instance_id,start,start+49999,800)
    _,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
    assert len(page['items'])==500 and page['next_cursor']==start+499
    assert len(chart['items'])<=800 and chart['bucket_seconds']>1
    assert sum(r['observed_seconds'] for r in chart['items'])==50000
    assert peak<8*1024*1024


def test_catalog_rollover_time_cursor(config,market):
    config=__import__("dataclasses").replace(config,pilot=False) # explicit continuous storage fixture
    market,start=seed(config,market,count=2,skip=())
    next_market=replace(market,instance_id='next-instance',starts_at=market.ends_at,ends_at=market.ends_at+timedelta(hours=1))
    store=ResearchStore(config)
    at=next_market.starts_at
    socket=ws(next_market,at);load(socket,next_market,at)
    store.write(capture(socket,[next_market],at),{},[]);store.close('TEST_STOPPED',{})
    query=ResearchQuery(config)
    first=query.catalog(market.definition.asset.value,'1h',start,int(at.timestamp())+2,limit=1)
    second=query.catalog(market.definition.asset.value,'1h',start,int(at.timestamp())+2,after=first['next_cursor'],limit=1)
    assert first['items'][0]['instance_id']==market.instance_id and second['items'][0]['instance_id']=='next-instance'
    assert second['next_cursor'] is None
    assert query.catalog('BTC','5m',start,int(at.timestamp())+2)['items']==[]


def test_query_deadline_cannot_escape_to_financial_handler(config,market):
    market,start=seed(config,market)
    query=ResearchQuery(config)
    with pytest.raises(ResearchUnavailable):
        with query.connect() as db:
            db.set_progress_handler(lambda:1,1)
            db.execute('SELECT count(*) FROM snapshots').fetchone()


def test_csv_multiple_chunks_exactly_once_and_export_throttle(config,market,tmp_path):
    market,start=seed(config,market,count=310,skip=(3,))
    app=create_app(replace(app_for(tmp_path).state.config,research=replace(config,enabled=False)))
    app.state.runtime.recorder.resource_pressure=lambda:''
    async def run():
        async with running_client(app) as client:
            await login(client)
            q=dict(instance=market.instance_id,start=start,end=start+309)
            for _ in range(2):
                response=await client.get(PREFIX+'/research/export.csv',params=q)
                assert response.status_code==200
                rows=list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))
                assert len(rows)==309 and len({r['second'] for r in rows})==309
                assert rows[-1]['second']==str(start+309)
            assert (await client.get(PREFIX+'/research/export.csv',params=q)).status_code==429
    asyncio.run(run())


def test_legacy_writer_insert_keeps_index_and_duplicate_coverage(config,market):
    config=__import__("dataclasses").replace(config,pilot=False) # explicit continuous storage fixture
    market,start=seed(config,market,count=1,skip=())
    store=ResearchStore(config)
    at=datetime.fromtimestamp(start,timezone.utc)
    socket=ws(market,at);load(socket,market,at)
    # Existing data counts as covered after restart, without inventing a new row.
    store.write(capture(socket,[market],at),{'family_audit':{market.definition.key:{'eligible_seconds':1,'unknown_seconds':0}}},[])
    entry=next(f for f in ResearchQuery(config).summary()['families'] if f['family']==market.definition.key)
    assert entry['coverage_percent']==100 and entry['missing_seconds']==0 and entry['last_run_saved_samples']==0
    # Emulate the previous recorder's exact INSERT statement: SQL trigger keeps
    # the index coherent even during a code-only rollback.
    row=store.db.execute('SELECT * FROM snapshots LIMIT 1').fetchone()
    with store.db:store.db.execute('INSERT OR IGNORE INTO snapshots VALUES(?,?,?,?,?)',(row[0],start+1,*row[2:]))
    assert ResearchQuery(config).summary()['saved_samples']==2
    store.close('TEST_STOPPED',{})


def test_real_timeout_retains_single_worker_until_disk_returns(config):
    reads=ResearchReads(MarketRecorder(config));reads.recorder.resource_pressure=lambda:''
    gate=threading.Event();reads.query.summary=lambda:gate.wait(5)
    async def run():
        with pytest.raises(HTTPException) as error:await reads.read('summary')
        assert error.value.status_code==503
        with pytest.raises(HTTPException) as error:await reads.read('summary')
        assert error.value.status_code==429
        gate.set()
        for _ in range(100):
            if not reads.lock.locked():break
            await asyncio.sleep(.01)
        assert not reads.lock.locked()
    try:asyncio.run(run())
    finally:gate.set();reads.close()


def test_pipeline_pressure_rejects_only_research(tmp_path):
    app=app_for(tmp_path)
    before=app.state.runtime.database_ok
    app.state.runtime.loop_lag_seconds=.2
    assert app.state.runtime.recorder.resource_pressure()=='EVENT_LOOP_LAG'
    assert app.state.runtime.database_ok==before
    app.state.research.close()
