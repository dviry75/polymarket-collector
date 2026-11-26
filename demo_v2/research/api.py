"""Authenticated read-only routes with a single bounded research worker."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import csv
import io
import json
import re
import threading
import time
from typing import Literal

from fastapi import APIRouter,Depends,HTTPException,Query,Request
from fastapi.responses import StreamingResponse

from ..api.dependencies import require_demo_session
from .queries import ResearchQuery,ResearchUnavailable,MAX_RANGE

router=APIRouter(prefix='/demo/api/v1/research',dependencies=[Depends(require_demo_session)],tags=['Research'])


class ResearchReads:
    def __init__(self,recorder):
        self.recorder=recorder
        self.query=ResearchQuery(recorder.config,pressure=lambda:recorder.resource_pressure())
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='demo-research-read')
        self.lock=threading.Lock()
        self.calls=[]
        self.export_lock=asyncio.Lock()
        self.export_calls=[]
        self.export_token=None

    async def read(self,method,*args,charge=True):
        # Use the same cached resource admission as the recorder; no telemetry
        # disk reads in HTTP handlers. Research is refused before trading is hurt.
        if self.recorder.resource_pressure():
            raise HTTPException(503,detail={'code':'RESEARCH_RESOURCE_PRESSURE'})
        now=time.monotonic()
        self.calls=[stamp for stamp in self.calls if now-stamp<60]
        if (charge and len(self.calls)>=90) or not self.lock.acquire(blocking=False):
            raise HTTPException(429,detail={'code':'RESEARCH_READ_LIMIT'},headers={'Retry-After':'2'})
        if charge:
            self.calls.append(now)
        def work():
            try:
                return getattr(self.query,method)(*args)
            finally:
                self.lock.release()
        task=asyncio.get_running_loop().run_in_executor(self.executor,work)
        try:
            # Cancellation does not free the slot while a kernel disk read is
            # stuck. No subsequent request can spawn/queue another reader.
            return await asyncio.wait_for(asyncio.shield(task),2.5)
        except (TimeoutError,ResearchUnavailable):
            # Consume a later worker exception if the HTTP deadline won first.
            if not task.done():
                task.add_done_callback(lambda f:f.exception() if not f.cancelled() else None)
            raise HTTPException(503,detail={'code':'RESEARCH_READ_UNAVAILABLE'}) from None

    def close(self):
        self.executor.shutdown(wait=False,cancel_futures=True)


def bounds(start,end):
    if start<0 or end<start or end>253402300799 or end-start>MAX_RANGE:
        raise HTTPException(422,detail={'code':'RESEARCH_RANGE_MAX_31_DAYS'})


def instance_id(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9:_-]{0,159}',value):
        raise HTTPException(422,detail={'code':'RESEARCH_INVALID_INSTANCE'})
    return value


@router.get('/status')
async def status(request:Request):
    reads=request.app.state.research
    try:
        durable=await reads.read('summary')
    except HTTPException as exc:
        durable=dict(available=False,read_error=exc.detail['code'],families=[],saved_samples=None)
    live=reads.recorder.status()
    reason=live['reason']
    state='ACTIVE' if live['active'] else 'OFF' if reason in ('OFF','STOPPED') else 'STARTING' if reason=='STARTING' else 'STOPPED'
    used=durable.get('budget_used_bytes')
    return dict(state=state,live=live,durable=durable,
                control=request.app.state.runtime.research_control.status(),
                budget_percent=100*used/reads.recorder.config.budget_bytes if used is not None else None)


@router.get('/markets')
async def markets(request:Request,asset:Literal['BTC','ETH'],timeframe:Literal['5m','15m','1h'],
                  start:int=Query(ge=0),end:int=Query(ge=0),cursor:str|None=Query(None,max_length=250),limit:int=Query(50,ge=1,le=100)):
    bounds(start,end)
    after=None
    if cursor:
        try:
            after=json.loads(cursor)
            if not isinstance(after,list) or len(after)!=2 or type(after[0])!=int or not 0<=after[0]<=253402300799:
                raise ValueError()
            instance_id(after[1])
        except (ValueError,TypeError):
            raise HTTPException(422,detail={'code':'RESEARCH_INVALID_CURSOR'}) from None
    result=await request.app.state.research.read('catalog',asset,timeframe,start,end,after,limit)
    if result['next_cursor'] is not None:
        result['next_cursor']=json.dumps(result['next_cursor'],separators=(',',':'))
    return result


@router.get('/snapshots')
async def snapshots(request:Request,instance:str=Query(max_length=160),start:int=Query(ge=0),end:int=Query(ge=0),
                    cursor:int|None=Query(None,ge=0,le=253402300799),limit:int=Query(100,ge=1,le=500)):
    bounds(start,end)
    return await request.app.state.research.read('samples',instance_id(instance),start,end,cursor,limit)


@router.get('/chart')
async def chart(request:Request,instance:str=Query(max_length=160),start:int=Query(ge=0),end:int=Query(ge=0),points:int=Query(400,ge=20,le=800)):
    bounds(start,end)
    return await request.app.state.research.read('chart',instance_id(instance),start,end,points)


@router.get('/quality')
async def quality(request:Request,instance:str=Query(max_length=160),start:int=Query(ge=0),end:int=Query(ge=0)):
    bounds(start,end)
    return await request.app.state.research.read('quality',instance_id(instance),start,end)


@router.get('/export.csv')
async def export(request:Request,instance:str=Query(max_length=160),start:int=Query(ge=0),end:int=Query(ge=0)):
    bounds(start,end)
    instance=instance_id(instance)
    # One instance <=24h (<=86,401 paired rows), chunks of 128 rows. No spool
    # files and no open SQLite transaction while waiting for a slow client.
    if end-start>86400:
        raise HTTPException(422,detail={'code':'RESEARCH_CSV_MAX_24_HOURS'})
    reads=request.app.state.research
    now=time.monotonic()
    reads.export_calls=[t for t in reads.export_calls if now-t<60]
    if reads.export_lock.locked() or len(reads.export_calls)>=2:
        raise HTTPException(429,detail={'code':'RESEARCH_EXPORT_LIMIT'},headers={'Retry-After':'60'})
    # Fix the upper bound at request time, even while recording appends.
    end=min(end,int(time.time()))
    await reads.export_lock.acquire()
    reads.export_calls.append(now)
    token=object()
    reads.export_token=token
    def release():
        if reads.export_token is token:
            reads.export_token=None
            if reads.export_lock.locked():
                reads.export_lock.release()
    # Also expire a response abandoned before the async iterator is entered.
    cleanup=asyncio.get_running_loop().call_later(35,release)
    try:
        first=await reads.read('samples',instance,start,end,None,128)
    except BaseException:
        cleanup.cancel();release()
        raise
    async def chunks():
        buffer=io.StringIO(newline='')
        writer=csv.writer(buffer)
        fields=['bid','bid_quantity','ask','ask_quantity','state']
        writer.writerow(['second','captured_at','instance_id']+[side+'_'+key for side in ('up','down') for key in fields])
        yield '\ufeff'+buffer.getvalue()
        page=first
        deadline=time.monotonic()+30
        while True:
            buffer.seek(0);buffer.truncate(0)
            for row in page['items']:
                writer.writerow([row['second'],row['captured_at'],row['instance_id']]+[row[side].get(key) for side in ('up','down') for key in fields])
            yield buffer.getvalue()
            cursor=page['next_cursor']
            if cursor is None:
                break
            if time.monotonic()>deadline or await request.is_disconnected():
                # Interrupted downloads must not masquerade as complete CSV.
                raise RuntimeError('RESEARCH_CSV_INTERRUPTED')
            page=await reads.read('samples',instance,start,end,cursor,128,charge=False)
    async def stream():
        try:
            async with asyncio.timeout(30):
                async for chunk in chunks():
                    yield chunk
        finally:
            cleanup.cancel();release()
    return StreamingResponse(stream(),media_type='text/csv; charset=utf-8',headers={
        'Content-Disposition':'attachment; filename="demo-market-research.csv"','X-Content-Type-Options':'nosniff',
        'X-Research-Range':str(start)+'-'+str(end),'X-Accel-Buffering':'no'})


from pydantic import UUID4
from ..domain.trading import FrozenModel
from .mail_export import ResearchExportFilter

class ResearchMailRequest(FrozenModel):
    recipient: str
    filters: ResearchExportFilter
    request_id: UUID4


@router.get('/mail-exports')
def mail_exports(request:Request):
    return request.app.state.exports.view()


@router.post('/mail-exports',status_code=202)
def queue_mail_export(body:ResearchMailRequest,request:Request,principal=Depends(require_demo_session)):
    return request.app.state.exports.enqueue(body.recipient,body.filters.model_dump(),body.request_id,
        principal.subject,kind='research')
