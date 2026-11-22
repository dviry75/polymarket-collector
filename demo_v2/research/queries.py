"""Bounded, query-only research projection. Never opens the financial database.

One reader at a time; 1 MiB SQLite cache, VM-step deadline, indexed cursor reads.
No file/directory creation when research is OFF or not provisioned.
"""
from contextlib import contextmanager
import json
from itertools import islice
import math
import sqlite3
import time

from .recorder import APPLICATION_ID, MARKER
from .storage import StorageFence

FAMILIES=tuple(a+'-'+f for a in ('BTC','ETH') for f in ('5m','15m','1h'))
MAX_RANGE=31*86400
RESPONSE_BYTES=1024*1024


def bounded_rows(cursor,limit):
    rows=[]
    size=0
    for row in cursor:
        size+=sum(len(value.encode()) for value in row if isinstance(value,str))
        if size>RESPONSE_BYTES:
            if not rows:
                raise ResearchUnavailable('RESEARCH_ROW_TOO_LARGE')
            return rows,True
        rows.append(row)
        if len(rows)>limit:
            return rows[:limit],True
    return rows,False



class ResearchUnavailable(Exception):
    pass


class ResearchQuery:
    def __init__(self,config,pressure=lambda:False):
        self.config=config
        self.pressure=pressure
        self.fence=StorageFence(config)

    @contextmanager
    def connect(self):
        root=self.config.root
        if root is None:
            yield None
            return
        try:
            self.fence.check()
            if root!=root.resolve():
                raise ResearchUnavailable('STORAGE_ALIAS')
            marker=root/'.demo-market-research'
            if marker.is_symlink() or marker.stat().st_size>128 or marker.read_text()!=MARKER:
                raise ResearchUnavailable('STORAGE_OWNERSHIP')
            path=root/'research.sqlite3'
            if not path.exists():
                yield None
                return
            if any(p.is_symlink() or (p.exists() and p.stat().st_nlink!=1) for p in (path,path.with_name(path.name+'-wal'),path.with_name(path.name+'-shm'))):
                raise ResearchUnavailable('STORAGE_ALIAS')
            db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.05)
            try:
                deadline=time.monotonic()+1.5
                last_pressure_check=[0.]
                def interrupt():
                    now=time.monotonic()
                    if now>deadline:
                        return 1
                    if now-last_pressure_check[0]>.05:
                        last_pressure_check[0]=now
                        if self.pressure():
                            return 1
                    return 0
                db.set_progress_handler(interrupt,1000)
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA cache_size=-1024')
                db.execute('PRAGMA mmap_size=0')
                db.execute('PRAGMA temp_store=MEMORY')
                if db.execute('PRAGMA application_id').fetchone()[0]!=APPLICATION_ID:
                    raise ResearchUnavailable('STORAGE_SCHEMA')
                if db.execute('PRAGMA user_version').fetchone()[0]!=1:
                    raise ResearchUnavailable('STORAGE_SCHEMA')
                if db.execute("SELECT value FROM control WHERE key='read_index_version'").fetchone()!=('1',):
                    raise ResearchUnavailable('STORAGE_INDEX_INCOMPLETE')
                db.execute('BEGIN')
                yield db
            finally:
                db.close()
        except ResearchUnavailable:
            raise
        except (sqlite3.Error,OSError,ValueError):
            # Do not let the financial app's SQLite exception handler classify a
            # disconnected research disk as a financial database fault.
            raise ResearchUnavailable('RESEARCH_STORAGE_OR_QUERY_UNAVAILABLE') from None

    def catalog(self,asset,frame,start,end,after=None,limit=50):
        with self.connect() as db:
            if db is None:
                return dict(items=[],next_cursor=None)
            # first_second/id is an indexed, stable catalog cursor. Last sample
            # can change while the recorder appends without shifting pagination.
            params=[asset,frame,end,start]
            clause=''
            if after is not None:
                clause=' AND (m.first_second,m.instance_id)>(?,?)'
                params.extend(after)
            cursor=db.execute('''SELECT c.metadata,m.first_second,m.last_second,m.samples
                FROM market_index m JOIN catalog c USING(instance_id)
                WHERE m.asset=? AND m.timeframe=? AND m.first_second<=? AND m.last_second>=?'''
                +clause+' ORDER BY m.first_second,m.instance_id LIMIT ?',(*params,limit+1))
            rows,more=bounded_rows(cursor,limit)
            items=[dict(json.loads(r[0]),first_second=r[1],last_second=r[2],samples=r[3]) for r in rows]
            return dict(items=items,next_cursor=[rows[-1][1],items[-1]['instance_id']] if more else None)

    def samples(self,instance,start,end,after=None,limit=100):
        with self.connect() as db:
            if db is None:
                return dict(items=[],next_cursor=None)
            cursor=db.execute('''SELECT second,captured_at,up,down FROM snapshots
                WHERE instance_id=? AND second>=? AND second<=? AND second>? ORDER BY second LIMIT ?''',
                (instance,start,end,start-1 if after is None else after,limit+1))
            rows,more=bounded_rows(cursor,limit)
            items=[dict(instance_id=instance,second=r[0],captured_at=r[1],up=json.loads(r[2]),down=json.loads(r[3])) for r in rows]
            return dict(items=items,next_cursor=items[-1]['second'] if more else None)

    def chart(self,instance,start,end,points=600):
        # Choose one REAL sample per fixed time bucket (not an interpolated
        # price). Count, min/max price and first/last second expose aggregation
        # and missing seconds. Non-READY values are retained, never connected.
        width=max(1,math.ceil((end-start+1)/points))
        with self.connect() as db:
            if db is None:
                return dict(items=[],bucket_seconds=width)
            rows=[]
            # Separate indexed bucket ranges avoid GROUP BY's unbounded
            # in-memory sort of every snapshot in a long requested range.
            for left in range(start,end+1,width):
                right=min(end,left+width-1)
                row=db.execute('''SELECT min(second),max(second),count(*),
                    min(CAST(json_extract(up,'$.bid') AS REAL)),max(CAST(json_extract(up,'$.ask') AS REAL)),
                    min(CAST(json_extract(down,'$.bid') AS REAL)),max(CAST(json_extract(down,'$.ask') AS REAL))
                    FROM snapshots WHERE instance_id=? AND second BETWEEN ? AND ?''',
                    (instance,left,right)).fetchone()
                if row[2]:
                    rows.append(row)
            items=[]
            response_size=0
            for first,last,count,umin,umax,dmin,dmax in rows:
                at,up,down=db.execute('SELECT captured_at,up,down FROM snapshots WHERE instance_id=? AND second=?',(instance,first)).fetchone()
                response_size+=len(at)+len(up)+len(down)
                if response_size>RESPONSE_BYTES:
                    raise ResearchUnavailable('RESEARCH_CHART_REDUCE_RANGE')
                items.append(dict(instance_id=instance,second=first,captured_at=at,up=json.loads(up),down=json.loads(down),
                    bucket_first=first,bucket_last=last,observed_seconds=count,
                    gap_within_bucket=count!=last-first+1,up_range=[umin,umax],down_range=[dmin,dmax]))
            return dict(items=items,bucket_seconds=width)

    def summary(self):
        with self.connect() as db:
            if db is None:
                return dict(available=False,saved_samples=0,last_saved_at=None,families=[],last_run=None)
            count,last=db.execute('SELECT coalesce(sum(samples),0),max(last_second) FROM market_index').fetchone()
            run=db.execute('SELECT started_at,stopped_at,status,metrics FROM runs ORDER BY started_at DESC LIMIT 1').fetchone()
            metrics=json.loads(run[3]) if run else {}
            # A fixed six-family aggregate. Never load historical snapshots.
            families=[]
            for family in FAMILIES:
                asset,frame=family.split('-')
                n=db.execute('SELECT coalesce(sum(samples),0) FROM market_index WHERE asset=? AND timeframe=?',(asset,frame)).fetchone()[0]
                audit=metrics.get('family_audit',{}).get(family)
                saved=metrics.get('family_saved_seconds',{}).get(family,0)
                covered=metrics.get('family_covered_seconds',{}).get(family,saved)
                quality=metrics.get('family_saved_quality',{}).get(family,{})
                expected=audit.get('eligible_seconds',0) if audit else 0
                unknown=audit.get('unknown_seconds',0) if audit else None
                families.append(dict(family=family,saved_samples=n,last_run_saved_samples=saved,last_run_covered_seconds=covered,audit=audit,
                    coverage_percent=100*covered/expected if expected and unknown==0 and not metrics.get('missed_cycles') and run[2]!='INTERRUPTED' and covered<=expected else None,
                    missing_seconds=max(0,expected-covered) if audit else None,
                    ready_percent=100*quality.get('READY',0)/(covered*2) if covered else None,
                    stale_percent=100*quality.get('STALE',0)/(covered*2) if covered else None))
            path=self.config.root/'research.sqlite3'
            storage=sum(p.stat().st_size for p in (path,path.with_name(path.name+'-wal'),path.with_name(path.name+'-shm')) if p.exists())
            files=list(islice(self.config.root.iterdir(),65))
            budget_used=sum(p.stat().st_size for p in files) if len(files)<=64 and all(p.is_file() and not p.is_symlink() for p in files) else None
            return dict(available=True,budget_used_bytes=budget_used,saved_samples=count,last_saved_second=last,storage_bytes=storage,
                families=families,last_run=dict(started_at=run[0],stopped_at=run[1],reason=run[2],metrics=metrics) if run else None)

    def quality(self,instance,start,end):
        with self.connect() as db:
            if db is None:
                return dict(samples=0,ready_percent=None,stale_percent=None,empty_percent=None,missing_seconds=None)
            row=db.execute('''SELECT count(*),min(second),max(second),
                coalesce(sum((json_extract(up,'$.state')='READY')+(json_extract(down,'$.state')='READY')),0),
                coalesce(sum((json_extract(up,'$.state')='STALE')+(json_extract(down,'$.state')='STALE')),0),
                coalesce(sum((json_extract(up,'$.state')='EMPTY')+(json_extract(down,'$.state')='EMPTY')),0)
                FROM snapshots WHERE instance_id=? AND second BETWEEN ? AND ?''',(instance,start,end)).fetchone()
            n,first,last,ready,stale,empty=row
            # This is observed-span completeness only. Eligibility evidence is
            # separately reported from the last run's family audit, never guessed.
            return dict(samples=n,first_second=first,last_second=last,
                ready_percent=100*ready/(2*n) if n else None,stale_percent=100*stale/(2*n) if n else None,
                empty_percent=100*empty/(2*n) if n else None,missing_seconds=last-first+1-n if n else None,
                coverage_basis='OBSERVED_SPAN_ONLY',coverage_percent=100*n/(last-first+1) if n else None)
