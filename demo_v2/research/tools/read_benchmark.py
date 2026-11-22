"""Controlled local API/1Hz-writer comparison, never production/network/SMTP.

PYTHONPATH=.:./polymarket-collector python -m demo_v2.research.tools.read_benchmark --phase-seconds 10
Uses new temporary owned DBs, a fake session and a simulated six-family feed.
This is not a representative VM/SSD/decision-load baseline or a real pilot.
"""
import argparse
import asyncio
from datetime import datetime,timedelta,timezone
import hashlib
import json
from pathlib import Path
import tempfile
import time

import httpx

from ...app import create_app
from ...config import DemoConfig
from ...domain.models import market_definitions
from ..recorder import RecorderConfig,ResearchStore,MARKER
from .benchmark import rss,io


def percentile(values,p):
    return sorted(values)[min(len(values)-1,int(len(values)*p))] if values else None


async def measure(seconds):
    with tempfile.TemporaryDirectory(prefix='demo-research-api-measure-') as folder:
        root=Path(folder)/'research';root.mkdir();(root/'.demo-market-research').write_text(MARKER)
        research=RecorderConfig(root=root,require_volume=False,require_cgroup=False,free_floor_bytes=0)
        now=int(time.time())
        metadata=[]
        for definition in market_definitions():
            if definition.asset.value not in ('BTC','ETH'):continue
            key='CONTROLLED_'+definition.key
            metadata.append(dict(instance_id=key,asset=definition.asset.value,timeframe=definition.timeframe.value,
                starts_at=datetime.fromtimestamp(now-1800,timezone.utc).isoformat(),ends_at=datetime.fromtimestamp(now+1800,timezone.utc).isoformat(),
                up_token_id=key+'_UP',down_token_id=key+'_DOWN',schema_version=1))
        token=dict(state='READY',bid='0.400000000000000001',ask='0.6',bid_quantity='12.123456789012345678',ask_quantity='99.00000001')
        store=ResearchStore(research)
        for tick in range(1800):
            second=now-1800+tick
            store.write([(m,second,datetime.fromtimestamp(second,timezone.utc).isoformat(),token,token) for m in metadata],{},[])
        store.close('CONTROLLED_SEED',{})
        settings=DemoConfig(data_dir=Path(folder)/'financial',research=research,public_data_enabled=False,
            login_username='controlled-test',login_password_hash='sha256:'+hashlib.sha256(b'controlled-only-password').hexdigest(),
            session_secret='controlled-test-secret-at-least-32-characters')
        app=create_app(settings)
        # Deliberately bypass resource admission ONLY in this temporary fixture;
        # testing the workload does not establish real cgroup headroom.
        app.state.runtime.recorder.resource_pressure=lambda:''
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://controlled-test') as client:
                response=await client.post('/demo/api/v1/auth/login',json={'username':'controlled-test','password':'controlled-only-password'})
                assert response.status_code==200
                output={'scope':'CONTROLLED_LOCAL_TEMPORARY_DATABASES_ONLY','phase_seconds':seconds,'seed_samples':10800,
                        'real_vm_baseline':False,'real_recording':False,'decision_load':'IDLE_NO_RULES_NO_POSITIONS'}
                async def phase(writer):
                    lag=[];latency=[];pipeline=[];peak=rss();before_io=io();cpu=time.process_time();start=time.monotonic();stop=asyncio.Event()
                    async def heartbeat():
                        previous=time.monotonic()
                        while not stop.is_set():
                            await asyncio.sleep(.01);at=time.monotonic();lag.append(max(0,at-previous-.01)*1000);previous=at
                    async def writing():
                        if not writer:return
                        def open_store():return ResearchStore(research)
                        from concurrent.futures import ThreadPoolExecutor
                        executor=ThreadPoolExecutor(max_workers=1)
                        loop=asyncio.get_running_loop()
                        disk=await loop.run_in_executor(executor,open_store)
                        try:
                            while not stop.is_set():
                                second=int(time.time())
                                rows=[(m,second,datetime.fromtimestamp(second,timezone.utc).isoformat(),token,token) for m in metadata]
                                await loop.run_in_executor(executor,disk.write,rows,{},[])
                                try:await asyncio.wait_for(stop.wait(),1)
                                except TimeoutError:pass
                        finally:
                            await loop.run_in_executor(executor,disk.close,'CONTROLLED_STOPPED',{})
                            executor.shutdown()
                    heart=asyncio.create_task(heartbeat());writes=asyncio.create_task(writing())
                    try:
                        for _ in range(max(1,seconds*2)):
                            for path,params in [('/trades',{}),('/kpi',{}),('/research/chart',dict(instance=metadata[0]['instance_id'],start=now-1800,end=now+seconds+60,points=400)),('/research/snapshots',dict(instance=metadata[0]['instance_id'],start=now-1800,end=now+seconds+60,limit=100))]:
                                stamp=time.perf_counter();response=await client.get('/demo/api/v1'+path,params=params)
                                assert response.status_code==200,(path,response.status_code)
                                latency.append((path,(time.perf_counter()-stamp)*1000))
                            p=app.state.runtime.pipeline_health()
                            pipeline.append(dict(loop_lag=p['loop_lag_seconds'],queue_max=max(s['depth'] for s in p['streams'].values()),owner_rpc=p['owner_last_rpc_seconds'],owner_alive=p['owner_alive']))
                            peak=max(peak,rss())
                            await asyncio.sleep(max(0,.5-(time.monotonic()-start)%0.5))
                    finally:
                        stop.set();await heart;await writes
                    after_io=io()
                    return dict(wall_seconds=time.monotonic()-start,cpu_seconds=time.process_time()-cpu,peak_main_rss_bytes=peak,
                        io_write_bytes=after_io['write_bytes']-before_io['write_bytes'],io_read_bytes=after_io['read_bytes']-before_io['read_bytes'],
                        loop_lag_p99_ms=percentile(lag,.99),loop_lag_max_ms=max(lag),
                        api_p95_ms={path:percentile([v for p,v in latency if p==path],.95) for path in {p for p,v in latency}},
                        queue_max=max(p['queue_max'] for p in pipeline),owner_alive_all=all(p['owner_alive'] for p in pipeline))
                output['reads_only']=await phase(False)
                app.state.research.calls.clear()  # separate controlled rate windows
                output['reads_plus_1hz_writer']=await phase(True)
                return output


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--phase-seconds',type=int,default=10)
    args=parser.parse_args()
    if not 5<=args.phase_seconds<=20:parser.error('controlled phase must be 5..20 seconds')
    print(json.dumps(asyncio.run(measure(args.phase_seconds)),indent=2))
