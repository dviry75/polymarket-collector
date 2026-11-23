"""Manual DEMO-only export queue, one low-priority child, bounded private files.

LIVE's queue/worker pattern is a reference only. No LIVE imports/config/state.
SMTP uncertainty is terminal: never automatically re-send an accepted/unknown job.
"""
import asyncio
from dataclasses import dataclass
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import resource
import shutil
import smtplib
import tempfile
import time
from uuid import UUID, uuid4

from fastapi import HTTPException

from .api.read_model import TradeFilter
from .trade_workbook import build_workbook, ExportLimit

RECIPIENTS = ('danielhershkovitz8@gmail.com','str.shmuel@gmail.com','dvir@dvirtechnologies.com')
ACTIVE = {'QUEUED','BUILDING','SENDING'}
MAX_JOBS = 100
MAX_WALL_SECONDS = 240
PUBLIC_FIELDS = {'id','recipient','filters','status','created_at','completed_at','error','row_count','file_bytes','snapshot_at','kind'}


@dataclass(frozen=True)
class ExportConfig:
    data_dir: Path
    db_path: Path
    mail: object
    research: object = None


def now():return datetime.now(timezone.utc).isoformat()


@contextmanager
def locked(directory, *, write=True):
    directory=Path(directory)
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(directory/'.lock',os.O_RDWR|os.O_CREAT,0o600)
    with os.fdopen(fd,'a') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        path=directory/'jobs.json'
        jobs=json.loads(path.read_text()) if path.exists() else []
        if not isinstance(jobs,list) or len(jobs)>MAX_JOBS:raise ValueError('Invalid export queue')
        yield jobs
        if not write:return
        fd,tmp=tempfile.mkstemp(prefix='.jobs-',dir=directory)
        try:
            with os.fdopen(fd,'w') as out:
                json.dump(jobs,out,ensure_ascii=False,separators=(',',':'));out.flush();os.fsync(out.fileno())
            os.replace(tmp,path)
        finally:
            with suppress(FileNotFoundError):os.unlink(tmp)


def transition(directory,job_id,status,**fields):
    with locked(directory) as jobs:
        job=next(j for j in jobs if j['id']==job_id)
        job.update(status=status,**fields)
        if status not in ACTIVE:job['completed_at']=now()
        return dict(job)


def run_job(config,directory,job_id,*,transport=None):
    """Child-only entrypoint. SQLite opens mode=ro; mail runs after closing it."""
    directory=Path(directory)
    if not re.fullmatch('[a-f0-9]{32}',job_id):raise ValueError('Invalid export id')
    with locked(directory) as jobs:
        job=next(j for j in jobs if j['id']==job_id)
        if job['status']!='QUEUED':return
        job.update(status='BUILDING')
        job=dict(job)
    research=job.get('kind')=='research'
    path=None;created=False
    status='FAILED';error='EXPORT_FAILED';details={}
    try:
        if job['recipient'] not in RECIPIENTS or not config.mail.enabled:raise ValueError('Mail unavailable')
        if research:
            from .research.mail_export import export_path, build_research_workbook
            path=export_path(config.research,job_id)
        else:
            path=directory/('demo-trades-'+job_id+'.xlsx')
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd);created=True
        details=build_research_workbook(config.research,job['filters'],path) if research else build_workbook(config,job['filters'],path)
        if research:
            from .research.mail_export import memory_guard
            memory_guard(config.research,reserve=16*1024*1024+4*details['file_bytes'])()
        transition(directory,job_id,'SENDING',**details)
        status='UNKNOWN';error='SMTP_RESULT_UNCERTAIN'
        item={'id':'demo-export-'+job_id,'recipient':job['recipient'],
            'subject':'ייצוא עסקאות מסונן — '+str(details['row_count'])+' עסקאות',
            'body':'מצורף דוח Excel של כל עסקאות DEMO התואמות לסינון שנבחר.\n'
                'הסיכום והעסקאות הופקו מאותה תמונת נתונים, בעת ההפקה.\n'
                'זמן תמונת הנתונים (UTC): '+details['snapshot_at']+'\n'
                'פרטי הסינון נמצאים בגיליון הסיכום. כל הזמנים המוצגים בגיליונות לפי שעון ישראל.'}
        if research:
            item.update(subject='ייצוא נתוני מחקר שוק — '+str(details['row_count'])+' צילומים',
                body='מצורף Excel של צילומי השוק השמורים לפי המופע וטווח הזמן שנבחרו. המחירים ביחידות 0–1; אין השלמת נתונים חסרים. פרטי הסינון בגיליון הסיכום.')
        (transport or config.mail.send)(item,attachment=path)
        status,error='SENT',''
    except ExportLimit as exc:
        status,error='FAILED',str(exc)
    except (smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPAuthenticationError,smtplib.SMTPDataError):
        status,error='FAILED','SMTP_REJECTED'
    except Exception:
        # No raw SMTP errors, DB contents, credentials or mail bodies in logs/API.
        pass
    finally:
        if path is not None and created:
            if research:
                with suppress(Exception):export_path(config.research,job_id).unlink()
            else:
                with suppress(OSError):path.unlink()
        transition(directory,job_id,status,error=error,**details)


def _child(config,directory,job_id,transport=None):
    os.nice(19)
    resource.setrlimit(resource.RLIMIT_AS,(256*1024*1024,256*1024*1024))
    resource.setrlimit(resource.RLIMIT_CPU,(120,121))
    run_job(config,directory,job_id,transport=transport)


class TradeExports:
    def __init__(self,config):
        self.config=config
        self.worker_config=ExportConfig(config.data_dir,config.db_path,config.mail,config.research)
        self.research_pressure=lambda:False
        self.directory=config.data_dir/'trade-exports'
        self.process=None;self.active_id=None;self.started_at=0
        self.task=None
        self.stop=asyncio.Event()

    def view(self):
        with locked(self.directory,write=False) as jobs:
            recent=[{k:v for k,v in j.items() if k in PUBLIC_FIELDS} for j in jobs[-5:]][::-1]
        return {'recipients':list(RECIPIENTS),'transport_enabled':self.config.mail.enabled,
            'jobs':recent,'timezone':'Asia/Jerusalem'}

    def enqueue(self,recipient,filters,request_id,subject,*,kind='trades'):
        if kind=='research':
            from .research.mail_export import ResearchExportFilter
            filters=ResearchExportFilter.model_validate(filters).model_dump(mode='json')
        elif kind=='trades':
            filters=TradeFilter.model_validate(filters).model_dump(mode='json',exclude_none=True)
        else:raise ValueError('Invalid export kind')
        if recipient not in RECIPIENTS:raise HTTPException(422,detail={'code':'DEMO_EXPORT_RECIPIENT_INVALID'})
        if UUID(str(request_id)).version!=4:raise ValueError('Invalid request id')
        key=hashlib.sha256((subject+'\0'+str(request_id)).encode()).hexdigest()
        with locked(self.directory) as jobs:
            existing=next((j for j in jobs if j['request_key']==key),None)
            if existing:
                if existing['recipient']!=recipient or existing['filters']!=filters or existing.get('kind','trades')!=kind:
                    raise HTTPException(409,detail={'code':'DEMO_EXPORT_REQUEST_CONFLICT'})
                return {k:v for k,v in existing.items() if k in PUBLIC_FIELDS}
            if kind=='research':
                self.check_research()
            if not self.config.mail.enabled:raise HTTPException(503,detail={'code':'DEMO_EXPORT_MAIL_DISABLED'})
            if any(j['status'] in ACTIVE for j in jobs):raise HTTPException(429,detail={'code':'DEMO_EXPORT_BUSY'})
            if jobs and (datetime.now(timezone.utc)-datetime.fromisoformat(jobs[-1]['created_at'])).total_seconds()<60:
                raise HTTPException(429,detail={'code':'DEMO_EXPORT_RATE_LIMIT'})
            if shutil.disk_usage(self.directory).free<128*1024*1024:
                raise HTTPException(503,detail={'code':'DEMO_EXPORT_DISK_LOW'})
            job={'id':uuid4().hex,'request_key':key,'recipient':recipient,'filters':filters,
                'status':'QUEUED','created_at':now(),'error':''}
            if kind=='research':job['kind']=kind
            jobs.append(job)
            while len(jobs)>MAX_JOBS:jobs.pop(0)  # Operational receipts only; never trade history.
            return {k:v for k,v in job.items() if k in PUBLIC_FIELDS}

    def check_research(self):
        from .research.mail_export import check_available
        if self.research_pressure():raise HTTPException(503,detail={'code':'RESEARCH_RESOURCE_PRESSURE'})
        try:check_available(self.config.research)
        except Exception:raise HTTPException(503,detail={'code':'RESEARCH_EXPORT_UNAVAILABLE'}) from None

    def cleanup(self,job):
        if not re.fullmatch('[a-f0-9]{32}',job['id']):return
        if job.get('kind')=='research':
            from .research.mail_export import export_path
            with suppress(Exception):export_path(self.config.research,job['id']).unlink(missing_ok=True)
        else:(self.directory/('demo-trades-'+job['id']+'.xlsx')).unlink(missing_ok=True)

    def recover(self):
        with locked(self.directory) as jobs:
            for job in jobs:
                if job['status'] in ('BUILDING','SENDING'):
                    job.update(status='UNKNOWN' if job['status']=='SENDING' else 'FAILED',
                        error='WORKER_INTERRUPTED',completed_at=now())
                self.cleanup(job)

    def tick(self):
        if self.process:
            if self.process.is_alive() and time.monotonic()-self.started_at<MAX_WALL_SECONDS:return
            if self.process.is_alive():self.process.kill()
            self.process.join(timeout=2)
            with locked(self.directory) as jobs:
                job=next(j for j in jobs if j['id']==self.active_id)
                if job['status'] in ACTIVE:
                    job.update(status='UNKNOWN' if job['status']=='SENDING' else 'FAILED',
                        error='WORKER_INTERRUPTED',completed_at=now())
            self.cleanup(job)
            self.process.close();self.process=None;self.active_id=None
        with locked(self.directory,write=False) as jobs:
            pending=next((dict(j) for j in jobs if j['status']=='QUEUED'),None)
        if pending:
            if pending.get('kind')=='research':
                try:self.check_research()
                except Exception:
                    transition(self.directory,pending['id'],'FAILED',error='RESEARCH_EXPORT_UNAVAILABLE')
                    return
            self.active_id=pending['id'];self.started_at=time.monotonic()
            self.process=multiprocessing.get_context('spawn').Process(target=_child,
                args=(self.worker_config,self.directory,self.active_id),name='demo-trade-export')
            try:self.process.start()
            except Exception:
                self.process.close();self.process=None
                transition(self.directory,self.active_id,'FAILED',error='WORKER_UNAVAILABLE')
                self.active_id=None

    async def start(self):
        await asyncio.to_thread(self.recover)
        self.task=asyncio.create_task(self.run(),name='demo-trade-exports')

    async def run(self):
        while not self.stop.is_set():
            try:await asyncio.to_thread(self.tick)
            except Exception:
                # Retry queue supervision only; claimed/uncertain messages are
                # never placed back into QUEUED and never automatically resent.
                pass
            with suppress(asyncio.TimeoutError):await asyncio.wait_for(self.stop.wait(),timeout=1)

    async def close(self):
        self.stop.set()
        if self.task:await self.task
        if self.process:
            if self.process.is_alive():self.process.terminate()
            await asyncio.to_thread(self.process.join,3)
            if self.process.is_alive():self.process.kill();await asyncio.to_thread(self.process.join,2)
            self.process.close();self.process=None
        await asyncio.to_thread(self.recover)
