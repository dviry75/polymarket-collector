import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import multiprocessing
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi import HTTPException
import pytest

from conftest import open_position
from demo_v2.api.read_model import TradeFilter, TradeQuery, trade_page, kpi
from demo_v2.domain.trading import RuleSpec, ExitReason
from demo_v2.notifications import MailConfig
from demo_v2.trade_exports import TradeExports, RECIPIENTS, locked, transition, run_job
from demo_v2.trade_workbook import build_workbook, snapshot, cell, ExportLimit, NS
from test_api import app_for, login, PREFIX
from test_app_isolation import running_client


def sheets(path):
    result=[]
    with ZipFile(path) as archive:
        assert archive.testzip() is None
        for name in ['xl/worksheets/sheet1.xml','xl/worksheets/sheet2.xml']:
            root=ET.fromstring(archive.read(name));rows=[]
            for row in root.findall(f'{{{NS}}}sheetData/{{{NS}}}row'):
                values=[]
                for c in row:
                    if c.get('t')=='inlineStr':values.append(''.join(c.itertext()))
                    else:
                        v=c.find(f'{{{NS}}}v');values.append(Decimal(v.text) if v is not None else None)
                rows.append(values)
            result.append(rows)
    return result


def enabled(repository):
    return replace(repository.database.config,mail=MailConfig(enabled=True))


def test_complete_export_exceeds_page_and_totals_reconcile_without_history_changes(repository,market,tmp_path):
    rule=repository.create_rule(RuleSpec(name='=HYPERLINK("https://invalid.example")',markets=('ETH-1h',),entry_trigger='0.74',entry_frequency=20))
    for i in range(13):
        p=open_position(repository,rule,sequence=i+1)
        if i<4:repository.close_position(p['id'],price=Decimal('0.8'),sell_fee=Decimal('0.068'),reason=ExitReason.TAKE_PROFIT,occurred_at=datetime.now(timezone.utc),provenance={})
    before=trade_page(repository,TradeQuery(limit=200))
    assert len(trade_page(repository,TradeQuery(limit=10))['items'])==10
    path=tmp_path/'report.xlsx'
    info=build_workbook(enabled(repository),{},path)
    summary,rows=sheets(path)
    assert info['row_count']==13 and len(rows)==14
    assert len({row[0] for row in rows[1:]})==13
    assert all(row[2]==rule['spec'].name for row in rows[1:])
    assert all(row[9]==74 for row in rows[1:])
    assert dict((r[0],r[1]) for r in summary[1:])['סך עסקאות']==13
    assert sum(row[16] for row in rows[1:])==Decimal(kpi(repository,TradeFilter())['total_fees'])
    assert trade_page(repository,TradeQuery(limit=200))==before
    with ZipFile(path) as z:
        xml=z.read('xl/worksheets/sheet2.xml').decode()
        assert '<f' not in xml and 'rightToLeft="1"' in xml and '<autoFilter' in xml and 'state="frozen"' in xml


@pytest.mark.parametrize('filters',[{}, {'asset':'ETH','timeframe':'1h'}, {'timeframe':'5m'}, {'status':'CLOSED'},
    {'side':'DOWN'}, {'entry_elapsed_min_seconds':0,'entry_elapsed_max_seconds':300},
    {'movement_min':'0.1'}, {'from_date':'2030-01-01T00:00:00+00:00'}])
def test_export_uses_exact_shared_filter_cohort(repository,rule,tmp_path,filters):
    open_position(repository,rule)
    expected=trade_page(repository,TradeQuery(**filters,limit=200))
    path=tmp_path/'filtered.xlsx';info=build_workbook(enabled(repository),filters,path)
    rows=sheets(path)[1]
    assert info['row_count']==expected['total']
    assert [r[1] for r in rows[1:]]==[r['id'] for r in expected['items']]


def test_export_connection_is_read_only_and_consistent(repository,rule):
    first=open_position(repository,rule)
    with repository.database.connect() as c:c.execute('PRAGMA journal_mode=WAL')
    with snapshot(enabled(repository)) as c:
        assert c.execute('SELECT count(*) FROM demo_v2_positions').fetchone()[0]==1
        with pytest.raises(sqlite3.OperationalError):c.execute('DELETE FROM demo_v2_positions')
        open_position(repository,rule,sequence=2)
        assert c.execute('SELECT count(*) FROM demo_v2_positions').fetchone()[0]==1
    assert first['id'] in {r['id'] for r in repository.positions()}


def test_empty_zero_precision_xml_and_limits(repository,rule,tmp_path,monkeypatch):
    assert '<v>0</v>' in cell(Decimal(0),'A1')
    assert 'inlineStr' in cell(Decimal('0.12345678901234567890'),'A1')
    assert '\x01' not in cell('bad\x01<&','A1')
    path=tmp_path/'empty.xlsx';assert build_workbook(enabled(repository),{},path)['row_count']==0
    monkeypatch.setattr('demo_v2.trade_workbook.MAX_XLSX_BYTES',1)
    with pytest.raises(ExportLimit,match='ATTACHMENT_TOO_LARGE'):build_workbook(enabled(repository),{},tmp_path/'large.xlsx')


def test_queue_allowlist_idempotency_csrf_safe_data_and_rate_limit(repository):
    exports=TradeExports(enabled(repository));rid=uuid4()
    with pytest.raises(HTTPException) as e:exports.enqueue('attacker@example.com',{},rid,'user')
    assert e.value.status_code==422
    job=exports.enqueue(RECIPIENTS[0],{},rid,'user')
    assert exports.enqueue(RECIPIENTS[0],{},rid,'user')['id']==job['id']
    with pytest.raises(HTTPException) as e:exports.enqueue(RECIPIENTS[1],{},rid,'user')
    assert e.value.status_code==409
    with pytest.raises(HTTPException) as e:exports.enqueue(RECIPIENTS[1],{},uuid4(),'other')
    assert e.value.status_code==429
    assert 'request_key' not in str(exports.view()) and 'password' not in str(exports.view())
    transition(exports.directory,job['id'],'SENT')
    with pytest.raises(HTTPException) as e:exports.enqueue(RECIPIENTS[1],{},uuid4(),'user')
    assert e.value.status_code==429
    assert (exports.directory/'jobs.json').stat().st_mode&0o777==0o600
    assert exports.directory.stat().st_mode&0o777==0o700


def test_delivery_fake_smtp_attachment_and_uncertain_result_never_retries(repository,rule):
    open_position(repository,rule)
    config=enabled(repository);exports=TradeExports(config)
    job=exports.enqueue(RECIPIENTS[2],{},uuid4(),'user');calls=[]
    def fake(item,*,attachment):
        calls.append(item)
        assert item['recipient']==RECIPIENTS[2]
        assert len(sheets(attachment)[1])==2
        assert 'סינון' in item['body']
    run_job(config,exports.directory,job['id'],transport=fake)
    assert len(calls)==1 and exports.view()['jobs'][0]['status']=='SENT'
    run_job(config,exports.directory,job['id'],transport=fake)
    assert len(calls)==1  # A second worker cannot claim a completed request.
    assert not list(exports.directory.glob('*.xlsx'))
    with locked(exports.directory) as jobs:jobs[-1]['created_at']=(datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat()
    unknown=exports.enqueue(RECIPIENTS[0],{},uuid4(),'user')
    def uncertain(item,*,attachment):raise TimeoutError('private transport details must not escape')
    run_job(config,exports.directory,unknown['id'],transport=uncertain)
    assert exports.view()['jobs'][0]['status']=='UNKNOWN'
    assert 'private transport' not in str(exports.view())
    exports.recover();exports.tick()
    assert exports.process is None and exports.view()['jobs'][0]['status']=='UNKNOWN'


def test_recovery_and_disabled_transport_do_not_send(repository):
    config=enabled(repository);exports=TradeExports(config)
    job=exports.enqueue(RECIPIENTS[0],{},uuid4(),'user')
    transition(exports.directory,job['id'],'SENDING');exports.recover()
    assert exports.view()['jobs'][0]['status']=='UNKNOWN'
    disabled=TradeExports(replace(config,mail=MailConfig()))
    with pytest.raises(HTTPException) as e:disabled.enqueue(RECIPIENTS[0],{},uuid4(),'user')
    assert e.value.status_code==503


def test_api_session_csrf_filter_validation_and_queue(tmp_path):
    app=app_for(tmp_path)
    app.state.exports.config=replace(app.state.config,mail=MailConfig(enabled=True))
    # Queue/API contract test only: never start a real mail-capable child.
    async def no_worker():pass
    app.state.exports.start=no_worker
    async def run():
        async with running_client(app) as client:
            assert (await client.get(PREFIX+'/trade-exports')).status_code==401
            await login(client)
            assert (await client.get(PREFIX+'/trade-exports')).json()['recipients']==list(RECIPIENTS)
            payload={'recipient':RECIPIENTS[0],'filters':{'asset':'ETH','timeframe':'1h'},'request_id':str(uuid4())}
            csrf=client.headers.pop('X-Demo-CSRF')
            assert (await client.post(PREFIX+'/trade-exports',json=payload)).status_code==403
            client.headers['X-Demo-CSRF']=csrf
            bad={**payload,'filters':{'limit':10}}
            assert (await client.post(PREFIX+'/trade-exports',json=bad)).status_code==422
            assert (await client.post(PREFIX+'/trade-exports',json={**payload,'recipient':'bad@example.com'})).status_code==422
            response=await client.post(PREFIX+'/trade-exports',json=payload)
            assert response.status_code==202,response.text
            repeated=await client.post(PREFIX+'/trade-exports',json=payload)
            assert repeated.json()['id']==response.json()['id']
    asyncio.run(run())


def test_summary_and_rows_keep_one_snapshot_while_new_trades_arrive(repository,rule,tmp_path,monkeypatch):
    open_position(repository,rule)
    with repository.database.connect() as c:c.execute('PRAGMA journal_mode=WAL')
    from demo_v2 import trade_workbook
    original=trade_workbook.workbook_rows
    def during_export(conn,filters):
        open_position(repository,rule,sequence=2)
        yield from original(conn,filters)
    monkeypatch.setattr(trade_workbook,'workbook_rows',during_export)
    path=tmp_path/'consistent.xlsx';info=build_workbook(enabled(repository),{},path)
    assert info['row_count']==1
    assert len(sheets(path)[1])==2
    assert len(repository.positions())==2


def test_smtp_attachment_is_real_xlsx_and_addresses_are_single_recipient(tmp_path,monkeypatch):
    messages=[]
    class FakeSMTP:
        def __init__(self,*a,**k):pass
        def ehlo(self):pass
        def starttls(self,**k):pass
        def send_message(self,message,**kwargs):messages.append((message,kwargs))
        def quit(self):pass
        def close(self):pass
    monkeypatch.setattr('demo_v2.notifications.smtplib.SMTP',FakeSMTP)
    path=tmp_path/'safe.xlsx';path.write_bytes(b'fake-test-only-workbook')
    MailConfig(enabled=True).send({'id':'test-only','recipient':RECIPIENTS[1],'subject':'test','body':'test'},attachment=path)
    message,kwargs=messages[0]
    assert kwargs['to_addrs']==[RECIPIENTS[1]]
    attachment=list(message.iter_attachments())[0]
    assert attachment.get_content_type()=='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert attachment.get_payload(decode=True)==path.read_bytes()


def fake_child_transport(item,*,attachment):
    assert item['recipient'] in RECIPIENTS
    assert len(sheets(attachment)[1])==2


def test_spawn_child_builds_and_delivers_with_real_resource_limits_and_fake_transport(repository,rule):
    from demo_v2.trade_exports import _child
    open_position(repository,rule)
    exports=TradeExports(enabled(repository))
    job=exports.enqueue(RECIPIENTS[0],{},uuid4(),'test')
    process=multiprocessing.get_context('spawn').Process(target=_child,
        args=(exports.worker_config,exports.directory,job['id'],fake_child_transport))
    process.start();process.join(timeout=20)
    if process.is_alive():process.kill();process.join();pytest.fail('Export child exceeded test deadline')
    assert process.exitcode==0
    process.close()
    assert exports.view()['jobs'][0]['status']=='SENT'
