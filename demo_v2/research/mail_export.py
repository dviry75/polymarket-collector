"""Bounded research XLSX; shares the existing single manual-export child/queue.

Only recorded paired snapshots, one selected instance, at most 24h inclusive.
The DB is query-only. Private temporary attachment stays on the fenced volume.
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import shutil
import time

from pydantic import Field, model_validator
from ..domain.trading import FrozenModel
from ..resources import ResourceMonitor
from ..trade_workbook import write_workbook, ExportLimit, MAX_XLSX_BYTES
from .queries import ResearchQuery
from .storage import StorageFence

MAX_SECONDS=30

class ResearchExportFilter(FrozenModel):
    instance: str=Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9:_-]{0,159}$')
    start: int=Field(ge=0,le=253402300799,strict=True)
    end: int=Field(ge=0,le=253402300799,strict=True)

    @model_validator(mode='after')
    def range(self):
        if self.end<self.start or self.end-self.start>86400:
            raise ValueError('Research export requires a range of at most 24 hours')
        return self


def memory_guard(config,reserve=16*1024*1024):
    """Fresh child/service-cgroup counters, including children and file cache."""
    monitor=ResourceMonitor(config.root or Path('/tmp'))
    previous={}
    def check():
        if not config.require_cgroup:return
        try:
            sample=monitor._cgroup()
            limits=[sample[k] for k in ('memory_high_bytes','memory_max_bytes') if sample[k] is not None]
            events=sample['memory_events']
            if not limits or sample['memory_current_bytes']+reserve>=min(limits):
                raise ExportLimit('RESEARCH_RESOURCE_PRESSURE')
            if any(events.get(k,0)>previous.get(k,events.get(k,0)) for k in ('high','max','oom','oom_kill')):
                raise ExportLimit('RESEARCH_RESOURCE_PRESSURE')
            previous.update(events)
        except (OSError,ValueError,KeyError):
            raise ExportLimit('RESEARCH_RESOURCE_PRESSURE') from None
    return check


def check_available(config):
    if config.root is None:raise ExportLimit('RESEARCH_EXPORT_EMPTY')
    memory_guard(config,reserve=64*1024*1024)()
    if shutil.disk_usage(config.root).free<config.free_floor_bytes+MAX_XLSX_BYTES:
        raise ExportLimit('RESEARCH_EXPORT_DISK_LOW')
    with ResearchQuery(config).connect() as db:
        if db is None:raise ExportLimit('RESEARCH_EXPORT_EMPTY')


def export_path(config,job_id):
    if not re.fullmatch('[a-f0-9]{32}',job_id):raise ValueError('Invalid export id')
    StorageFence(config).check()
    if config.root is None or config.root!=config.root.resolve():raise ValueError('Storage unavailable')
    return config.root/('demo-market-research-'+job_id+'.xlsx')


def build_research_workbook(config,filters,path):
    filters=ResearchExportFilter.model_validate(filters)
    query=ResearchQuery(config)
    guard=memory_guard(config)
    guard()
    started=time.monotonic()
    with query.connect() as db:
        if db is None:raise ExportLimit('RESEARCH_EXPORT_EMPTY')
        # Establish one snapshot before both summary/count and chronological rows.
        metadata=db.execute('SELECT metadata FROM catalog WHERE instance_id=?',(filters.instance,)).fetchone()
        if metadata is None:raise ExportLimit('RESEARCH_EXPORT_EMPTY')
        market=json.loads(metadata[0])
        if market.get('asset') not in ('BTC','ETH'):raise ExportLimit('RESEARCH_EXPORT_SCOPE')
        end=min(filters.end,int(time.time()))
        where=' WHERE instance_id=? AND second BETWEEN ? AND ?'
        params=(filters.instance,filters.start,end)
        count=db.execute('SELECT count(*) FROM snapshots'+where,params).fetchone()[0]
        if not count:raise ExportLimit('RESEARCH_EXPORT_EMPTY')
        as_of=datetime.now(timezone.utc)
        def interrupt():return int(time.monotonic()-started>MAX_SECONDS)
        db.set_progress_handler(interrupt,1000)
        summary=[('נתוני מחקר שוק DEMO','ערך'),('מועד תמונת הנתונים — שעון ישראל',as_of),
            ('נכס',market['asset']),('חלון זמן',market['timeframe']),('מופע שוק',filters.instance),
            ('מתחילת UTC — כולל',datetime.fromtimestamp(filters.start,timezone.utc).isoformat()),
            ('עד UTC — כולל',datetime.fromtimestamp(end,timezone.utc).isoformat()),
            ('צילומים בפועל',count),('מחירים','יחידות 0–1; להכפלה בסנטים ×100'),
            ('דיוק','ערכים מדויקים נשמרים כטקסט כאשר Excel אינו מייצג אותם בדיוק'),
            ('נתונים חסרים','אין השלמה או אינטרפולציה; איכות וכמויות מקוריות נשמרות'),
            ('היקף','כל הצילומים השמורים במופע ובטווח, ללא הגבלת עמוד; שני הצדדים UP/DOWN')]
        keys=('bid','bid_quantity','ask','ask_quantity','state')
        def rows():
            yield ('שנייה Unix','זמן צילום UTC','מופע שוק',*[side+' '+key for side in ('UP','DOWN') for key in keys])
            cursor=db.execute('SELECT second,captured_at,up,down FROM snapshots'+where+' ORDER BY second',params)
            for i,row in enumerate(cursor):
                if i%128==0:
                    guard();query.fence.check()
                    if time.monotonic()-started>MAX_SECONDS:raise ExportLimit('RESEARCH_EXPORT_TIMEOUT')
                values=[]
                for side in row[2:]:
                    book=json.loads(side)
                    values.extend(Decimal(str(book[k])) if book.get(k) is not None and k!='state' else book.get(k) for k in keys)
                yield row[0],row[1],filters.instance,*values
        written=write_workbook(path,summary,rows(),detail_name='צילומי שוק',widths=(18,30,48,*([24]*10)))
        if written!=count:raise ValueError('Research snapshot mismatch')
        query.fence.check();guard()
    size=Path(path).stat().st_size
    if size>MAX_XLSX_BYTES:raise ExportLimit('ATTACHMENT_TOO_LARGE')
    return dict(row_count=written,file_bytes=size,snapshot_at=as_of.isoformat())
