"""Bounded best-level research recorder. No network or financial DB access."""
import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import fcntl
import math
from pathlib import Path
import queue
import shutil
import sqlite3
import threading
import time
import uuid

from ..providers.subscriptions import current_instances
from .storage import StorageFence, VolumeIdentity

RESERVE = 8 * 1024 * 1024
APPLICATION_ID = 1146245715
MARKER = "DEMO_OBSERVED_MARKET_RESEARCH_V1\n"
# Root-controlled stop latch. Only research observes it; app/trading stay alive.
STOP_FILE = Path("/run/polymarket-demo-research.stop")


@dataclass(frozen=True)
class RecorderConfig:
    enabled: bool = False
    pilot: bool = True
    root: Path | None = None
    protected_dir: Path | None = None
    budget_bytes: int = 200_000_000
    free_floor_bytes: int = 4_000_000_000
    duration_seconds: float = 86400
    queue_cycles: int = 8
    storage_approved: bool = False
    require_volume: bool = True
    require_cgroup: bool = True
    volume: VolumeIdentity | None = None

    def __post_init__(self):
        limit = 200_000_000 if self.pilot else 250_000_000_000
        if not RESERVE < self.budget_bytes <= limit:
            raise ValueError('Research budget exceeds mode limit or lacks reserve')
        if not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0 or (self.pilot and self.duration_seconds > 86400):
            raise ValueError('Pilot duration must be <=24h')
        if not 1 <= self.queue_cycles <= 8 or self.free_floor_bytes < 0:
            raise ValueError('Invalid recorder bounds')
        if self.enabled and (not self.storage_approved or self.root is None):
            raise ValueError('Explicit approved research storage required')
        if self.root is not None:
            raw = Path(self.root).absolute()
            if raw != raw.resolve():
                raise ValueError('Research path must not contain symlinks')
            object.__setattr__(self, 'root', raw)

    @classmethod
    def from_env(cls, env):
        return cls(enabled=env.get('DEMO_RESEARCH_ENABLED','false').lower()=='true',
            pilot=env.get('DEMO_RESEARCH_MODE','pilot')!='continuous',
            volume=VolumeIdentity.from_env(env),
            root=Path(env['DEMO_RESEARCH_DIR']) if env.get('DEMO_RESEARCH_DIR') else None,
            storage_approved=env.get('DEMO_RESEARCH_STORAGE_APPROVED','false').lower()=='true',
            budget_bytes=int(env.get('DEMO_RESEARCH_BUDGET_BYTES','200000000')),
            duration_seconds=float(env.get('DEMO_RESEARCH_DURATION_SECONDS','86400')))


def targets(instances, now):
    return tuple(i for i in current_instances(instances, now).values()
                 if i.definition.asset.value in {'BTC','ETH'}
                 and i.definition.timeframe.value in {'5m','15m','1h'})


def token_sample(data, instance, token, now):
    shard = getattr(data, 'shards', {}).get(instance.definition.timeframe.value, data)
    result = dict(state='NOT_LISTENING', generation=None, exchange_ms=None, receipt_ms=None,
                  bid=None, bid_quantity=None, ask=None, ask_quantity=None)
    if shard is None or getattr(shard,'token_map',{}).get(token) != instance:
        return result
    result['generation'] = shard.generation
    book = shard.books.books.get(token)
    result['state'] = 'AWAITING_SNAPSHOT'
    if shard.status != 'CONNECTED' or not book or not book.snapshot_loaded or book.source_generation != shard.generation:
        return result
    result.update(exchange_ms=book.last_exchange_timestamp_ms, receipt_ms=book.last_received_at_ms)
    if not book.ready:
        return result
    # The book and its quantities are copied without yielding; no mutation can
    # interleave on the owning event loop. No advertised quote substitutes depth.
    for side, price, levels in (('bid',book.best_bid,book.bids),('ask',book.best_ask,book.asks)):
        result[side] = str(price) if price is not None else None
        result[side+'_quantity'] = str(levels[price]) if price is not None else None
    fresh = all(t is not None and 0 <= now.timestamp()*1000-t <= shard.stale_seconds*1000
                for t in (book.last_exchange_timestamp_ms,book.last_received_at_ms))
    if not fresh or not shard.token_ready(token):
        result['state'] = 'STALE'
    else:
        result['state'] = 'EMPTY' if book.best_bid is None and book.best_ask is None else 'READY'
    return result


def capture(data, instances, now):
    rows = []
    for i in targets(instances,now):
        metadata = dict(instance_id=i.instance_id,asset=i.definition.asset.value,timeframe=i.definition.timeframe.value,
            condition_id=i.condition_id,up_token_id=i.up_token_id,down_token_id=i.down_token_id,
            starts_at=i.starts_at.isoformat(),ends_at=i.ends_at.isoformat(),external_id=i.external_id,
            slug=i.slug,metadata_source=i.metadata_source,family_id=i.definition.family_id,
            family_provenance=i.definition.provenance,schema_version=1)
        rows.append((metadata,int(now.timestamp()),now.astimezone(timezone.utc).isoformat(),
                     token_sample(data,i,i.up_token_id,now),token_sample(data,i,i.down_token_id,now)))
    return rows


class ResearchStore:
    def __init__(self, config):
        self.config=config
        self.root=config.root
        self.fence=StorageFence(config)
        self.fence.check()
        if not self.root or not self.root.is_dir():
            raise ValueError('Dedicated research directory must already exist')
        marker=self.root/'.demo-market-research'
        if not marker.is_file() or marker.is_symlink():
            raise ValueError('Operator-created research ownership marker required')
        with marker.open() as source:
            marker_content=source.read(128)
        if marker_content!=MARKER:
            raise ValueError('Operator-created research ownership marker required')
        self.guard()
        self._lock=(self.root/'.writer.lock').open('a')
        try:
            fcntl.flock(self._lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self._lock.close()
            raise OSError('RESEARCH_WRITER_ALREADY_RUNNING') from None
        target=self.root/'research.sqlite3'
        if target.exists():
            with sqlite3.connect(target.as_uri()+'?mode=ro',uri=True) as existing:
                if existing.execute('PRAGMA application_id').fetchone()[0]!=APPLICATION_ID:
                    raise ValueError('Refusing foreign research database')
                if existing.execute('PRAGMA user_version').fetchone()[0]!=1:
                    raise ValueError('Unsupported research schema')
        self.db=sqlite3.connect(self.root/'research.sqlite3', timeout=0.2)
        if self.db.execute('PRAGMA page_size').fetchone()[0]!=4096:
            raise ValueError('Unsupported research page size')
        self.db.execute('PRAGMA application_id='+str(APPLICATION_ID))
        self.db.execute('PRAGMA user_version=1')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA cache_size=-1024')
        self.db.execute('PRAGMA temp_store=MEMORY')
        self.db.execute('PRAGMA mmap_size=0')
        self.db.execute('PRAGMA wal_autocheckpoint=128')
        self.db.execute('PRAGMA journal_size_limit=0')
        self.db.execute('PRAGMA max_page_count='+str((config.budget_bytes-RESERVE)//4096))
        needs_index=not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_index'").fetchone()
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY CHECK(version=1));
        INSERT OR IGNORE INTO schema_version VALUES(1);
        CREATE TABLE IF NOT EXISTS catalog(instance_id TEXT PRIMARY KEY, metadata TEXT NOT NULL, resolution TEXT);
        CREATE TABLE IF NOT EXISTS snapshots(instance_id TEXT NOT NULL REFERENCES catalog(instance_id),
          second INTEGER NOT NULL, captured_at TEXT NOT NULL, up TEXT NOT NULL, down TEXT NOT NULL,
          PRIMARY KEY(instance_id,second)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, started_at TEXT NOT NULL, stopped_at TEXT,
          status TEXT NOT NULL, metrics TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS gaps(run_id TEXT, at TEXT, reason TEXT, cycles INTEGER, samples INTEGER);
        CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS market_index(
          instance_id TEXT PRIMARY KEY REFERENCES catalog(instance_id), asset TEXT NOT NULL, timeframe TEXT NOT NULL,
          first_second INTEGER NOT NULL, last_second INTEGER NOT NULL, samples INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS research_family_time ON market_index(asset,timeframe,first_second,instance_id);
        CREATE INDEX IF NOT EXISTS research_runs_time ON runs(started_at,id);
        CREATE TRIGGER IF NOT EXISTS research_sample_index AFTER INSERT ON snapshots BEGIN
          INSERT INTO market_index
            SELECT NEW.instance_id,json_extract(metadata,'$.asset'),json_extract(metadata,'$.timeframe'),
              NEW.second,NEW.second,1 FROM catalog WHERE instance_id=NEW.instance_id
            ON CONFLICT(instance_id) DO UPDATE SET
              first_second=min(first_second,excluded.first_second),
              last_second=max(last_second,excluded.last_second),samples=samples+1;
        END;
        UPDATE runs SET status='INTERRUPTED' WHERE stopped_at IS NULL;
        ''')
        if needs_index:
            if self.db.execute('SELECT count(*) FROM (SELECT 1 FROM snapshots LIMIT 10001)').fetchone()[0]>10000:
                raise OSError('RESEARCH_INDEX_REQUIRES_OFFLINE_REVIEW')
            # Once-only research-schema projection; never touch the financial DB.
            deadline=time.monotonic()+1.5
            self.db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            try:
                with self.db:
                    self.db.execute('''INSERT OR IGNORE INTO market_index
                        SELECT c.instance_id,json_extract(c.metadata,'$.asset'),json_extract(c.metadata,'$.timeframe'),
                        min(s.second),max(s.second),count(*) FROM catalog c JOIN snapshots s USING(instance_id)
                        GROUP BY c.instance_id''')
                    self.db.execute("INSERT OR REPLACE INTO control VALUES('read_index_version','1')")
            finally:
                self.db.set_progress_handler(None,0)
        if self.db.execute("SELECT value FROM control WHERE key='read_index_version'").fetchone()!=('1',):
            raise OSError('RESEARCH_INDEX_REQUIRES_OFFLINE_REVIEW')
        self.duration_remaining=config.duration_seconds
        if config.pilot:
            now=time.time()
            self.db.execute("INSERT OR IGNORE INTO control VALUES('pilot_started',?)",(str(now),))
            self.db.execute("INSERT OR IGNORE INTO control VALUES('pilot_duration',?)",(str(config.duration_seconds),))
            first=float(self.db.execute("SELECT value FROM control WHERE key='pilot_started'").fetchone()[0])
            duration=min(config.duration_seconds,float(self.db.execute("SELECT value FROM control WHERE key='pilot_duration'").fetchone()[0]))
            prior=self.db.execute('SELECT status,metrics FROM runs')
            elapsed=sum(float(json.loads(m).get('run_elapsed_seconds',0))+(8 if status=='INTERRUPTED' else 0) for status,m in prior)
            self.duration_remaining=min(duration-(now-first),duration-elapsed)
            self.db.commit()
            if now<first or self.duration_remaining<=0:
                raise OSError('PILOT_WINDOW_EXHAUSTED_OR_CLOCK_BACKWARD')
        if config.pilot and self.db.execute('SELECT 1 FROM runs LIMIT 1').fetchone():
            self.db.close()
            self._closed=True
            self._lock.close()
            raise OSError('PILOT_REARM_REQUIRED')
        self._saved_families=Counter()
        self._covered_families=Counter()
        self._saved_quality={}
        self.run_id=uuid.uuid4().hex
        self.db.execute('INSERT INTO runs VALUES(?,?,NULL,?,?)',
                        (self.run_id,datetime.now(timezone.utc).isoformat(),'RECORDING','{}'))
        self.db.commit()

    def __del__(self):
        # Also release ownership when initialization fails before close().
        if hasattr(self,'db') and not getattr(self,'_closed',False):
            self.db.close()
        if hasattr(self,'_lock'):
            self._lock.close()

    def guard(self):
        self.fence.check()
        if self.root != self.root.resolve():
            raise ValueError('Research root alias changed')
        size=0
        for path in self.root.rglob('*'):
            if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
                raise ValueError('Research files must not be aliases')
            if path.is_file():
                size+=path.stat().st_size
        if size+RESERVE >= self.config.budget_bytes:
            raise OSError('RESEARCH_BUDGET_RESERVE')
        for directory in (self.root,self.config.protected_dir):
            if directory is not None and shutil.disk_usage(directory).free < self.config.free_floor_bytes+RESERVE:
                raise OSError('DISK_SAFETY_FLOOR')
        self.bytes_used=size
        self.peak_bytes=max(getattr(self,'peak_bytes',0),size)
        self.warning='85_PERCENT' if size>=self.config.budget_bytes*.85 else '70_PERCENT' if size>=self.config.budget_bytes*.7 else ''
        return size

    def write(self, rows, metrics, gaps):
        if len(rows)>6 or sum(len(json.dumps(row)) for row in rows)>65536:
            raise ValueError('Research batch exceeds bounded six-market payload')
        self.guard()
        added=0
        saved=self._saved_families.copy()
        covered=self._covered_families.copy()
        qualities={key:value.copy() for key,value in self._saved_quality.items()}
        with self.db:
            for metadata,second,at,up,down in rows:
                key=metadata['instance_id']
                encoded=json.dumps(metadata,sort_keys=True)
                previous=self.db.execute('SELECT metadata FROM catalog WHERE instance_id=?',(key,)).fetchone()
                if previous and previous[0]!=encoded:
                    raise ValueError('RESEARCH_IDENTITY_CHANGED')
                self.db.execute('INSERT OR IGNORE INTO catalog VALUES(?,?,NULL)',(key,encoded))
                inserted=self.db.execute('INSERT OR IGNORE INTO snapshots VALUES(?,?,?,?,?)',
                    (key,second,at,json.dumps(up),json.dumps(down))).rowcount
                added+=inserted
                family=metadata['asset']+'-'+metadata['timeframe']
                covered[family]+=1
                if inserted:
                    saved[family]+=1
                    persisted=(up,down)
                else:
                    existing=self.db.execute('SELECT up,down FROM snapshots WHERE instance_id=? AND second=?',(key,second)).fetchone()
                    persisted=tuple(json.loads(value) for value in existing)
                quality=qualities.setdefault(family,Counter())
                for token in persisted:
                    quality[token['state']]+=1
            for reason,cycles,samples in gaps:
                self.db.execute('INSERT INTO gaps VALUES(?,?,?,?,?)',
                    (self.run_id,datetime.now(timezone.utc).isoformat(),reason,cycles,samples))
            self.db.execute('UPDATE runs SET metrics=? WHERE id=?',(json.dumps(dict(metrics,family_saved_seconds=dict(saved),family_covered_seconds=dict(covered),family_saved_quality={k:dict(v) for k,v in qualities.items()})),self.run_id))
        self._saved_families,self._covered_families,self._saved_quality=saved,covered,qualities
        self.guard()  # includes the committed WAL before checkpoint
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        return added

    def link_resolution(self, evidence):
        row=self.db.execute('SELECT metadata,resolution FROM catalog WHERE instance_id=?',(evidence.instance_id,)).fetchone()
        if not row:
            return False
        metadata=json.loads(row[0])
        if (evidence.source!='GAMMA_PUBLIC_CLOSED_UMA_RESOLVED' or
            evidence.winner_token_id not in (metadata['up_token_id'],metadata['down_token_id'])):
            raise ValueError('Unverified research resolution')
        if row[1] is not None and json.loads(row[1])['winner_token_id']!=evidence.winner_token_id:
            raise ValueError('Conflicting official research resolution')
        self.guard()
        with self.db:
            self.db.execute('UPDATE catalog SET resolution=? WHERE instance_id=?',
                (json.dumps(dict(winner_token_id=evidence.winner_token_id,resolved_at=evidence.resolved_at.isoformat(),source=evidence.source)),evidence.instance_id))
        return True

    def close(self, reason, metrics):
        try:
            with self.db:
                self.db.execute('UPDATE runs SET stopped_at=?,status=?,metrics=? WHERE id=?',
                    (datetime.now(timezone.utc).isoformat(),reason,json.dumps(dict(metrics,family_saved_seconds=dict(self._saved_families),family_covered_seconds=dict(self._covered_families),family_saved_quality={k:dict(v) for k,v in self._saved_quality.items()})),self.run_id))
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            self.db.close()
            self._closed=True
            self._lock.close()

    @staticmethod
    def history(root, instance_id):
        db=sqlite3.connect((Path(root)/'research.sqlite3').as_uri()+'?mode=ro',uri=True)
        try:
            for second,at,up,down in db.execute('SELECT second,captured_at,up,down FROM snapshots WHERE instance_id=? ORDER BY second',(instance_id,)):
                yield dict(second=second,captured_at=at,up=json.loads(up),down=json.loads(down))
        finally:
            db.close()

    @staticmethod
    def backup(config, destination):
        StorageFence(config).check()
        root=config.root.resolve()
        destination=Path(destination).absolute()
        if destination.parent!=root or destination.exists() or destination.name=='research.sqlite3':
            raise ValueError('Backup needs a new file inside research root')
        with (root/'.writer.lock').open('a') as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                raise OSError('STOP_RECORDER_BEFORE_BACKUP') from None
            source=root/'research.sqlite3'
            if root!=config.root or any(p.is_symlink() for p in root.rglob('*')):
                raise ValueError('Backup root aliases forbidden')
            with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as src:
                src.execute('BEGIN')
                src.execute('SELECT count(*) FROM sqlite_master').fetchone()
                required=src.execute('PRAGMA page_count').fetchone()[0]*src.execute('PRAGMA page_size').fetchone()[0]+RESERVE
                used=sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
                if used+required>=config.budget_bytes:
                    raise OSError('BACKUP_STORAGE_RESERVE')
                for directory in (root,config.protected_dir):
                    if directory is not None and shutil.disk_usage(directory).free<config.free_floor_bytes+required:
                        raise OSError('BACKUP_STORAGE_RESERVE')
                with sqlite3.connect(destination) as dst:
                    src.backup(dst,pages=128)
                    if dst.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                        raise OSError('BACKUP_INTEGRITY')




class MarketRecorder:
    def __init__(self, config, *, clock=lambda:datetime.now(timezone.utc), monotonic=time.monotonic, io_clock=time.monotonic):
        self.io_clock=io_clock
        self.config,self.clock,self.monotonic=config,clock,monotonic
        self.active=False
        self.reason='OFF'
        self.metrics=Counter()
        self.quality=Counter()
        self.pending_gaps=Counter()
        self.queue=queue.Queue(maxsize=config.queue_cycles)
        self.thread=None
        self._slow_cycles=0
        self._pressure_cycles=0
        self.resource_snapshot=lambda:None
        self.pipeline_pressure=lambda:False
        self._connections={}
        self._coverage=Counter()
        self.stop_event=threading.Event()
        self.last_progress=None
        self.started=self.deadline=None
        self.duration_remaining=config.duration_seconds
        self.last_second=None
        self.bytes_used=0
        self.warning=''
        self.started_at=None
        self.last_saved_at=None
        self._family_audit={}
        self._last_instances={}

    def counters(self):
        return dict(self.metrics,quality=dict(self.quality),family_sampled_seconds=dict(self._coverage),family_audit={k:dict(v) for k,v in self._family_audit.items()})

    def status(self):
        return dict(active=self.active,configured_enabled=self.config.enabled,mode="pilot" if self.config.pilot else "continuous",reason=self.reason,metrics=dict(self.metrics),quality=dict(self.quality),family_sampled_seconds=dict(self._coverage),
                    queue_depth=self.queue.qsize(),bytes_used=self.bytes_used,warning=self.warning,
                    started_at=self.started_at,last_saved_at=self.last_saved_at,
                    active_families=getattr(self,'_active_families',0) if self.active else 0,budget_bytes=self.config.budget_bytes)

    def stop(self, reason='STOPPED'):
        if self.reason!=reason:
            logging.getLogger('demo.research').warning('research_recorder_stopped reason=%s',reason)
        self.active=False
        self.reason=reason
        self.stop_event.set()

    def gap(self, reason, cycles, samples):
        self.metrics['missed_cycles']+=cycles
        self.metrics['missed_samples']+=samples
        self.pending_gaps[(reason,'cycles')]+=cycles
        self.pending_gaps[(reason,'samples')]+=samples

    def offer_resolution(self, evidence):
        if self.active:
            try:
                self.queue.put_nowait(('resolution',evidence))
            except queue.Full:
                self.metrics['resolution_queue_drops']+=1
                self.stop('QUEUE_FULL')

    def resource_pressure(self):
        if STOP_FILE.exists() or STOP_FILE.is_symlink():
            return 'OPERATOR_STOP'
        pipeline = self.pipeline_pressure()
        if pipeline:
            return pipeline if isinstance(pipeline,str) else 'DECISION_PIPELINE_PRESSURE'
        sample=self.resource_snapshot()
        if sample is None:
            return 'CGROUP_UNAVAILABLE' if self.config.require_cgroup else ''
        stamp=sample.get('sampled_at')
        if stamp is None or not 0 <= (self.clock()-stamp).total_seconds() <= 6:
            return 'TELEMETRY_STALE'
        host=sample.get('host',{})
        process=sample.get('process',{})
        if host.get('ram_percent') is None or host.get('cpu_percent') is None:
            return 'TELEMETRY_UNAVAILABLE'
        if self.config.require_cgroup:
            cgroup=sample.get('cgroup',{})
            if cgroup.get('state')!='AVAILABLE':
                return 'CGROUP_UNAVAILABLE'
            current=cgroup.get('memory_current_bytes')
            high=cgroup.get('memory_high_bytes')
            maximum=cgroup.get('memory_max_bytes')
            if current is None or (high is None and maximum is None):
                return 'CGROUP_UNAVAILABLE'
            limits=[n for n in (high,maximum) if n is not None]
            if current+16*1024*1024>=min(limits):
                return 'CGROUP_HEADROOM'
            if any(cgroup.get('memory_events_delta',{}).get(key,0)>0 for key in ('high','max','oom','oom_kill')):
                return 'CGROUP_MEMORY_EVENT'
        if host['ram_percent']>=90 or (process.get('rss_bytes') or 0)>=384*1024*1024:
            return 'MEMORY'
        if host['cpu_percent']>=85:
            return 'CPU'
        return ''

    def tick(self, data, instances):
        if not self.active:
            return
        now_mono=self.monotonic()
        if now_mono-self.started>=self.duration_remaining:
            self.stop('PILOT_DURATION')
            return
        if now_mono<self.deadline:
            return
        if self.thread is not None and self.last_progress is not None and self.io_clock()-self.last_progress>2:
            self.gap('WRITER_STALLED',1,len(targets(instances,self.clock())))
            self.stop('WRITER_STALLED')
            return
        pressure=self.resource_pressure()
        if pressure in {'CGROUP_HEADROOM','CGROUP_MEMORY_EVENT','OPERATOR_STOP'}:
            self.gap('RESOURCE_PRESSURE',1,len(targets(instances,self.clock())))
            self.stop('RESOURCE_PRESSURE:'+pressure)
            return
        self._pressure_cycles=self._pressure_cycles+1 if pressure else 0
        if self._pressure_cycles>=3:
            self.stop('RESOURCE_PRESSURE:'+pressure)
            return
        if pressure in {'DECISION_QUEUE_DEPTH','DECISION_QUEUE_AGE'}:
            # Yield the entire cycle to real pending decision work. Do not copy
            # books, enqueue a disk batch or catch up these seconds later.
            self.gap(pressure,1,len(targets(instances,self.clock())))
            self.deadline=max(self.deadline+1,now_mono+1)
            return
        selected=targets(instances,self.clock())
        missed=max(0,int(now_mono-self.deadline))
        if missed:
            self.gap('SCHEDULER_LATE',missed,missed*len(selected))
            self._slow_cycles+=1
            if self._slow_cycles>=3:
                self.stop('SAMPLER_OVERLOAD')
                return
        else:
            self._slow_cycles=0
        self.deadline+=missed+1
        now=self.clock()
        second=int(now.timestamp())
        if self.last_second is not None and second<=self.last_second:
            self.gap('UTC_DUPLICATE_OR_BACKWARD',1,len(selected))
            return
        self.last_second=second
        started=time.perf_counter()
        rows=capture(data,selected,now)
        by_family={r[0]['asset']+'-'+r[0]['timeframe']:r for r in rows}
        for asset in ('BTC','ETH'):
            for frame in ('5m','15m','1h'):
                family=asset+'-'+frame
                audit=self._family_audit.setdefault(family,Counter())
                row=by_family.get(family)
                # Missed scheduler seconds have no captured eligibility evidence.
                # Never attribute them to a current instance retroactively.
                audit['unknown_seconds']+=missed
                audit['eligible_seconds' if row else 'unavailable_seconds']+=1
                if row:
                    old=self._last_instances.get(family)
                    if old is not None and old!=row[0]['instance_id']:
                        audit['rollovers']+=1
                    self._last_instances[family]=row[0]['instance_id']
                    shard=getattr(data,'shards',{}).get(frame,data)
                    if getattr(shard,'status','')!='CONNECTED':
                        audit['disconnected_seconds']+=1
        self._active_families=len(rows)
        shards=getattr(data,'shards',{'default':data})
        provider_reconnects=0
        for key,shard in shards.items():
            if shard is None:
                continue
            provider_reconnects+=getattr(shard,'reconnects',0)
            previous=self._connections.get(key)
            connected=getattr(shard,'status','')=='CONNECTED'
            generation=getattr(shard,'generation',None)
            if previous and previous['connected'] and not connected:
                self.metrics['observed_disconnects']+=1
                previous['lost_at']=now_mono
            if previous and generation!=previous['generation']:
                self.metrics['observed_generation_changes']+=1
            if previous and previous.get('lost_at') is not None and connected:
                relevant=[row for row in rows if key=='default' or row[0]['timeframe']==key]
                if relevant and all(token['state'] in ('READY','EMPTY') for row in relevant for token in row[3:]):
                    self.metrics['recovery_max_seconds']=max(self.metrics['recovery_max_seconds'],now_mono-previous['lost_at'])
                    previous['lost_at']=None
            self._connections[key]=dict(connected=connected,generation=generation,lost_at=previous.get('lost_at') if previous else None)
        self.metrics['provider_reconnects']=provider_reconnects
        for row in rows:
            self._coverage[row[0]['asset']+'-'+row[0]['timeframe']]+=1
        self.metrics['capture_max_us']=max(self.metrics['capture_max_us'],int((time.perf_counter()-started)*1e6))
        self.metrics['cycles']+=1
        self.metrics['missing_market_samples']+=6-len(rows)
        if len(rows)<6:
            self.pending_gaps[('MARKET_UNAVAILABLE','samples')]+=6-len(rows)
        for row in rows:
            for token in row[3:]:
                self.quality[token['state']]+=1
        gaps=[(reason,self.pending_gaps[(reason,'cycles')],self.pending_gaps[(reason,'samples')])
              for reason in {r for r,k in self.pending_gaps}]
        try:
            self.queue.put_nowait(('batch',(rows,self.counters(),gaps)))
            self.pending_gaps.clear()
        except queue.Full:
            self.gap('QUEUE_FULL',1,len(rows))
            self.stop('QUEUE_FULL')

    def _writer(self):
        store=None
        writer_cpu_start=time.thread_time()
        inflight=[]
        try:
            if self.stop_event.is_set():
                return
            store=ResearchStore(self.config)
            self.duration_remaining=store.duration_remaining
            self.started_at=datetime.now(timezone.utc).isoformat()
            self.started=self.monotonic()
            self.last_progress=self.io_clock()
            self.deadline=self.started
            if self.stop_event.is_set():
                return
            self.active=True
            self.reason='RECORDING'
            while not self.stop_event.is_set() or not self.queue.empty():
                try:
                    kind,item=self.queue.get(timeout=.2)
                except queue.Empty:
                    if self.monotonic()-self.started>=self.duration_remaining:
                        self.stop('PILOT_DURATION')
                    continue
                start=time.monotonic()
                self.metrics['run_elapsed_seconds']=max(0,self.monotonic()-self.started)
                self.metrics['writer_cpu_seconds']=time.thread_time()-writer_cpu_start
                if kind=='resolution':
                    store.link_resolution(item)
                else:
                    rows,metrics,gaps=item
                    inflight=rows
                    added=store.write(rows,metrics,gaps)
                    inflight=[]
                    self.metrics['written_samples']+=added
                    if rows:
                        self.last_saved_at=max(row[2] for row in rows)
                    self.metrics['duplicate_samples']+=len(rows)-added
                self.last_progress=self.io_clock()
                self.bytes_used=store.guard()
                self.metrics['peak_storage_bytes']=store.peak_bytes
                self.metrics['queue_high_water']=max(self.metrics['queue_high_water'],self.queue.qsize())
                self.warning=store.warning
                self.metrics['writer_max_ms']=max(self.metrics['writer_max_ms'],int((time.monotonic()-start)*1000))
                if time.monotonic()-start>1:
                    self.metrics['slow_batches']+=1
                    if self.metrics['slow_batches']>=3:
                        self.stop('WRITER_OVERLOAD')
                else:
                    self.metrics['slow_batches']=0
        except Exception as exc:
            self.stop('STORAGE_FAILURE:'+str(exc) if isinstance(exc,OSError) and str(exc).isupper() else 'RECORDER_FAILURE:'+type(exc).__name__)
            # Include accepted-but-not-written cycles in fault accounting.
            lost=len(inflight)
            lost_cycles=int(bool(inflight))
            while not self.queue.empty():
                kind,item=self.queue.get_nowait()
                if kind=='batch':
                    lost+=len(item[0])
                    lost_cycles+=1
            self.gap('WRITE_FAILURE_OR_UNCERTAIN',lost_cycles,lost)
            self.metrics['unwritten_cycles']+=lost_cycles
        finally:
            self.active=False
            self.metrics['writer_cpu_seconds']=time.thread_time()-writer_cpu_start
            if store:
                self.metrics['run_elapsed_seconds']=max(0,self.monotonic()-self.started) if self.started is not None else 0
                try:
                    gaps=[(r,self.pending_gaps[(r,'cycles')],self.pending_gaps[(r,'samples')])
                          for r in {reason for reason,k in self.pending_gaps}]
                    store.write([],self.counters(),gaps)
                except Exception:
                    self.metrics['final_gap_persist_failed']+=1
                try:
                    # Small terminal record can use the reserved margin even
                    # when normal sample admission has stopped at its budget.
                    store.close(self.reason,self.counters())
                except Exception:
                    self.metrics['final_state_persist_failed']+=1
                    store.db.close()
                    store._lock.close()

    async def start(self):
        if self.config.enabled and not self.stop_event.is_set():
            if self.config.require_cgroup:
                deadline=time.monotonic()+6
                while time.monotonic()<deadline:
                    sample=self.resource_snapshot()
                    if sample and sample.get('sampled_at') is not None and sample.get('host',{}).get('cpu_percent') is not None:
                        break
                    await asyncio.sleep(.05)
                    if self.stop_event.is_set():
                        return
                pressure=self.resource_pressure()
                if pressure:
                    self.stop('RESOURCE_ADMISSION:'+pressure)
                    return
            self.reason='STARTING'
            self.thread=threading.Thread(target=self._writer,name='demo-research-writer',daemon=True)
            self.thread.start()
            while self.thread.is_alive() and self.reason=='STARTING':
                await asyncio.sleep(.01)

    async def run(self, get_data, get_instances):
        while self.active:
            try:
                self.tick(get_data(),get_instances())
            except Exception:
                self.stop('CAPTURE_FAILURE')
            await asyncio.sleep(.02)

    async def close(self):
        self.stop_event.set()
        if self.active or self.reason=='STARTING':
            self.stop()
        if self.thread:
            await asyncio.to_thread(self.thread.join,2)
            if self.thread.is_alive():
                self.reason='WRITER_STOP_PENDING'
