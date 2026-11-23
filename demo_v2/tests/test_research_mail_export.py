"""Disposable BTC/ETH data and fake SMTP only."""
import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from demo_v2.app import create_app
from demo_v2.notifications import MailConfig
from demo_v2.research.mail_export import ResearchExportFilter,build_research_workbook
from demo_v2.trade_exports import TradeExports,RECIPIENTS,run_job,locked
from demo_v2.trade_workbook import ExportLimit
from demo_v2.research.queries import ResearchUnavailable
from test_research_api import seed
from test_market_recorder import config
from test_trade_exports import sheets
from test_api import app_for,login,PREFIX
from test_app_isolation import running_client


def setup(config,market,tmp_path):
    market,start=seed(config,market,count=205,skip=(3,))
    app=app_for(tmp_path/'app')
    settings=replace(app.state.config,research=replace(config,enabled=False),mail=MailConfig(enabled=True))
    return settings,dict(instance=market.instance_id,start=start,end=start+204)


def test_full_range_both_sides_precision_gaps_and_readonly(config,market,tmp_path):
    settings,filters=setup(config,market,tmp_path)
    before=(config.root/'research.sqlite3').read_bytes()
    path=tmp_path/'research.xlsx'
    info=build_research_workbook(config,filters,path)
    summary,rows=sheets(path)
    assert info['row_count']==204 and len(rows)==205
    assert rows[1][3]=='0.400000000000000001'
    assert rows[2][7]=='EMPTY' and rows[2][3] is None
    assert rows[3][12]=='STALE'
    assert [int(r[0]) for r in rows[1:]]==[filters['start']+i for i in range(205) if i!=3]
    assert 'אין השלמה' in str(summary)
    assert (config.root/'research.sqlite3').read_bytes()==before


@pytest.mark.parametrize('change',[{'instance':'../financial'},{'start':1,'end':86402},{'start':2,'end':1},{'start':'1'}])
def test_strict_scope(change):
    with pytest.raises(ValidationError):ResearchExportFilter(**dict(dict(instance='BTC_TEST',start=0,end=1),**change))


def test_queue_shared_allowlist_idempotency_fake_smtp_cleanup(config,market,tmp_path):
    settings,filters=setup(config,market,tmp_path)
    exports=TradeExports(settings);request=uuid4()
    with pytest.raises(HTTPException) as exc:exports.enqueue('bad@example.com',filters,request,'test',kind='research')
    assert exc.value.status_code==422
    job=exports.enqueue(RECIPIENTS[0],filters,request,'test',kind='research')
    assert exports.enqueue(RECIPIENTS[0],filters,request,'test',kind='research')['id']==job['id']
    with pytest.raises(HTTPException) as exc:exports.enqueue(RECIPIENTS[1],{},uuid4(),'test')
    assert exc.value.status_code==429
    seen=[]
    def send(item,*,attachment):
        assert attachment.parent==config.root and attachment.stat().st_mode&0o777==0o600
        assert sheets(attachment)[1][1][3]=='0.400000000000000001'
        seen.append(item['recipient'])
    run_job(exports.worker_config,exports.directory,job['id'],transport=send)
    assert seen==[RECIPIENTS[0]] and exports.view()['jobs'][0]['status']=='SENT'
    assert not list(config.root.glob('demo-market-research-*.xlsx'))
    run_job(exports.worker_config,exports.directory,job['id'],transport=send)
    assert len(seen)==1


def test_pressure_empty_and_worker_recheck_no_send(config,market,tmp_path):
    settings,filters=setup(config,market,tmp_path)
    exports=TradeExports(settings);exports.research_pressure=lambda:True
    with pytest.raises(HTTPException) as exc:exports.enqueue(RECIPIENTS[0],filters,uuid4(),'test',kind='research')
    assert exc.value.status_code==503
    exports.research_pressure=lambda:False
    job=exports.enqueue(RECIPIENTS[0],filters,uuid4(),'test',kind='research')
    exports.research_pressure=lambda:True
    exports.tick()
    assert exports.process is None and exports.view()['jobs'][0]['status']=='FAILED'
    with pytest.raises((ExportLimit,ResearchUnavailable)):build_research_workbook(config,dict(filters,instance='not_present'),tmp_path/'empty.xlsx')


def test_auth_csrf_fixed_recipients_and_range(config,market,tmp_path):
    settings,filters=setup(config,market,tmp_path)
    app=create_app(settings);app.state.runtime.recorder.resource_pressure=lambda:''
    async def run():
        async with running_client(app) as client:
            url=PREFIX+'/research/mail-exports'
            assert (await client.get(url)).status_code==401
            response=await login(client)
            csrf=response.json()["csrf_token"]
            del client.headers["X-Demo-CSRF"]
            assert (await client.get(url)).json()['recipients']==list(RECIPIENTS)
            payload=dict(recipient=RECIPIENTS[0],filters=filters,request_id=str(uuid4()))
            assert (await client.post(url,json=payload)).status_code==403
            client.headers['X-Demo-CSRF']=csrf
            assert (await client.post(url,json=dict(payload,recipient='evil@example.com'))).status_code==422
            assert (await client.post(url,json=dict(payload,filters=dict(filters,end=filters['start']+86401)))).status_code==422
            app.state.exports.research_pressure=lambda:True
            assert (await client.post(url,json=payload)).status_code==503
            app.state.exports.research_pressure=lambda:False
            response=await client.post(url,json=payload)
            assert response.status_code==202
            assert (await client.post(url,json=payload)).json()['id']==response.json()['id']
    asyncio.run(run())


def test_child_checks_current_cgroup_and_event_deltas(config,monkeypatch):
    from demo_v2.research.mail_export import memory_guard
    cfg=replace(config,require_cgroup=True)
    sample=dict(memory_current_bytes=100*1024*1024,memory_high_bytes=384*1024*1024,memory_max_bytes=512*1024*1024,memory_events={'high':9})
    monkeypatch.setattr('demo_v2.research.mail_export.ResourceMonitor._cgroup',lambda self:sample)
    guard=memory_guard(cfg);guard()
    sample['memory_events']={'high':10}
    with pytest.raises(ExportLimit):guard()
    sample['memory_current_bytes']=380*1024*1024
    with pytest.raises(ExportLimit):memory_guard(cfg)()


def test_research_smtp_uncertain_terminal_and_cleanup(config,market,tmp_path):
    settings,filters=setup(config,market,tmp_path)
    exports=TradeExports(settings)
    job=exports.enqueue(RECIPIENTS[0],filters,uuid4(),'test',kind='research')
    sent=[]
    def uncertain(item,*,attachment):
        sent.append(item['id']);raise TimeoutError('fake transport only')
    run_job(exports.worker_config,exports.directory,job['id'],transport=uncertain)
    assert exports.view()['jobs'][0]['status']=='UNKNOWN'
    run_job(exports.worker_config,exports.directory,job['id'],transport=uncertain)
    assert len(sent)==1 and not list(config.root.glob('demo-market-research-*.xlsx'))
