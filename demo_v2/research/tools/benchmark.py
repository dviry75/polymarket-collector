"""Isolated deterministic six-market measurement; no public network or SMTP.

Run: python -m demo_v2.research.tools.benchmark --seconds 3600
Output reports accelerated logical data duration separately from wall runtime.
Temporary owned databases are removed with TemporaryDirectory, never user data.
"""
import argparse
import asyncio
from datetime import datetime,timedelta,timezone
from decimal import Decimal
import gc
import hashlib
import json
from pathlib import Path
import tempfile
import time

from ...domain.models import MarketInstance,market_definitions
from ...providers.market_pool import MarketDataPool
from ...config import DemoConfig
from ...streams import TelemetryBuffer
from ..recorder import RecorderConfig,MarketRecorder,MARKER


def rss():
    return int(next(line.split()[1] for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmRSS:')))*1024


def io():
    return {line.split(':')[0]:int(line.split(':')[1]) for line in Path('/proc/self/io').read_text().splitlines()}


async def benchmark(seconds, real_seconds, temp_parent=None):
    with tempfile.TemporaryDirectory(prefix='demo-research-controlled-',dir=temp_parent) as tmp:
        root=Path(tmp)/'research'
        root.mkdir()
        (root/'.demo-market-research').write_text(MARKER)
        mono=[0.]
        wall=[datetime.now(timezone.utc)]
        pool=MarketDataPool(TelemetryBuffer(),generation_factory=lambda:1,config=DemoConfig(),on_issue=lambda *args:None)
        def make_instances():
            output=[]
            for definition in market_definitions():
                if definition.asset.value not in {'BTC','ETH'}:
                    continue
                key=definition.key
                start=int(wall[0].timestamp())//definition.expected_duration*definition.expected_duration
                digest=hashlib.sha256((key+str(start)).encode()).hexdigest()
                condition='0x'+digest
                up=str(int(hashlib.sha256((digest+'up').encode()).hexdigest(),16))
                down=str(int(hashlib.sha256((digest+'down').encode()).hexdigest(),16))
                output.append(MarketInstance(condition,definition,condition,up,down,
                    datetime.fromtimestamp(start,timezone.utc),datetime.fromtimestamp(start+definition.expected_duration,timezone.utc),
                    external_id=str(start),slug=key+'-controlled-recurring-'+str(start),
                    metadata_source='CONTROLLED_FIXTURE',verified=True))
            return output
        instances=make_instances()
        await pool.set_subscriptions(instances)
        def seed():
            for shard in pool.shards.values():
                for token in shard.token_map:
                    book=shard.books.books[token]
                    if book.snapshot_loaded:
                        continue
                    # Shared feed fixture: 100 levels per side, 12 tokens.
                    book.bids={Decimal(n)/1000:Decimal('123.123456789012345678') for n in range(300,400)}
                    book.asks={Decimal(n)/1000:Decimal('987.987654321098765432') for n in range(600,700)}
                    book.refresh_best_prices()
                    book.ready=book.snapshot_loaded=True
                    book.source_generation=1
        for shard in pool.shards.values():
            shard.begin_generation(1)
            shard.token_ready=lambda token:True
        seed()
        def refresh():
            for shard in pool.shards.values():
                for book in shard.books.books.values():
                    book.last_exchange_timestamp_ms=int(wall[0].timestamp()*1000)
                    book.last_received_at_ms=book.last_exchange_timestamp_ms+0
        from ...app import create_app
        import httpx
        app=create_app(DemoConfig(data_dir=Path(tmp)/'unused-financial'))
        client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://controlled-test')
        baseline_latency=[]
        for _ in range(200):
            before=time.perf_counter()
            assert (await client.get('/health')).status_code==200
            baseline_latency.append(time.perf_counter()-before)
        gc.collect()
        baseline=rss()
        start_io=io()
        cpu=time.process_time()
        wall_started=time.monotonic()
        recorder=MarketRecorder(RecorderConfig(enabled=True,storage_approved=True,root=root,free_floor_bytes=0,require_volume=False,require_cgroup=False),
            clock=lambda:wall[0],monotonic=lambda:mono[0])
        await recorder.start()
        assert recorder.active,recorder.status()
        peak_rss=baseline
        peak_disk=0
        latency=[]
        request_latency=[]
        phase_cpu=time.process_time()
        phase_wall=time.monotonic()
        async def heartbeat():
            previous=time.monotonic()
            last_request=0.
            while recorder.active:
                await asyncio.sleep(.001)
                now=time.monotonic()
                latency.append(max(0,now-previous-.001))
                previous=now
                if now-last_request>=.05:
                    last_request=now
                    before=time.perf_counter()
                    assert (await client.get('/health')).status_code==200
                    request_latency.append(time.perf_counter()-before)
                if len(request_latency)>20000:
                    del request_latency[:10000]
                if len(latency)>20000:
                    del latency[:10000]
        heartbeat_task=asyncio.create_task(heartbeat())
        phase_result={}
        for tick in range(seconds+real_seconds):
            if tick==seconds:
                phase_result=dict(accelerated_wall_seconds=time.monotonic()-phase_wall,
                    accelerated_cpu_seconds=time.process_time()-phase_cpu,
                    accelerated_writer_cpu_seconds=recorder.metrics['writer_cpu_seconds'])
                phase_cpu=time.process_time()
                phase_wall=time.monotonic()
            while recorder.queue.qsize()>=2:
                await asyncio.sleep(.001)
            mono[0]=float(tick)
            if any(i.ends_at<=wall[0] for i in instances):
                instances=make_instances()
                await pool.set_subscriptions(instances)
                seed()
            refresh()
            recorder.tick(pool,instances)
            if not recorder.active:
                raise RuntimeError(recorder.status())
            if tick>=seconds:
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(.0001)
            wall[0]+=timedelta(seconds=1)
            peak_rss=max(peak_rss,rss())
            peak_disk=max(peak_disk,sum(p.stat().st_size for p in root.iterdir() if p.exists()))
        phase_result.update(real_cadence_wall_seconds=time.monotonic()-phase_wall,
            real_cadence_cpu_seconds=time.process_time()-phase_cpu,
            real_cadence_writer_cpu_seconds=recorder.metrics['writer_cpu_seconds']-phase_result.get('accelerated_writer_cpu_seconds',0))
        await recorder.close()
        await heartbeat_task
        await client.aclose()
        actual_wall=time.monotonic()-wall_started
        end_io=io()
        files={p.name:p.stat().st_size for p in root.iterdir()}
        output=dict(phase_result,asgi_health_baseline_p99_ms=sorted(baseline_latency)[197]*1000,
            asgi_health_recording_p99_ms=sorted(request_latency)[int(len(request_latency)*.99)]*1000,
            logical_seconds=seconds+real_seconds,accelerated_seconds=seconds,
            real_cadence_seconds=real_seconds,wall_runtime_seconds=actual_wall,
            cpu_seconds=time.process_time()-cpu,baseline_shared_books_rss_bytes=baseline,
            peak_rss_bytes=peak_rss,incremental_rss_bytes=peak_rss-baseline,
            files_bytes=files,total_final_bytes=sum(files.values()),peak_all_files_bytes=max(peak_disk,recorder.metrics['peak_storage_bytes']),
            io_write_bytes=end_io['write_bytes']-start_io['write_bytes'],
            io_read_bytes=end_io['read_bytes']-start_io['read_bytes'],
            event_loop_lag_p99_ms=sorted(latency)[int(len(latency)*.99)]*1000,
            event_loop_lag_max_ms=max(latency)*1000,status=recorder.status())
        return output


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--seconds',type=int,default=3600)
    parser.add_argument('--real-seconds',type=int,default=30)
    parser.add_argument('--temp-parent',default=None)
    args=parser.parse_args()
    print(json.dumps(asyncio.run(benchmark(args.seconds,args.real_seconds,args.temp_parent)),indent=2))
