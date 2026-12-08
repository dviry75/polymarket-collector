"""Isolated rollback/alert checks: fake service operations and temporary files."""
from pathlib import Path
from types import SimpleNamespace
from datetime import timedelta
import asyncio

import pytest

from demo_v2.deploy import rollback_release
from demo_v2.health import ComponentHealth, HealthState
from test_notifications import service, enable, queue
from test_runtime import runtime
from demo_v2.providers.contracts import Providers

OLD='a'*40
NEW='b'*40


def fake_releases(tmp_path, monkeypatch):
    u=rollback_release.updater
    monkeypatch.setattr(u,'ROOT',tmp_path)
    monkeypatch.setattr(rollback_release.os,'geteuid',lambda:0)
    for sha in (OLD,NEW):
        for name in ('app/demo_v2/app.py','app/demo_v2/persistence/migrations.py','venv/bin/python','frontend/demo/index.html'):
            p=tmp_path/'releases'/sha/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('same')
    (tmp_path/'current').symlink_to(tmp_path/'releases'/NEW)
    monkeypatch.setattr(u,'property_value',lambda key:{'ActiveState':'active','User':'polymarket-demo-v2','MainPID':'0','Result':'success'}[key])
    events=[]
    monkeypatch.setattr(u,'run',lambda *args,**kw:events.append(args))
    monkeypatch.setattr(u,'wait_alive',lambda **kw:events.append(('alive',)))
    return u,events


def test_rollback_switches_code_only_without_db_restore(tmp_path,monkeypatch):
    u,events=fake_releases(tmp_path,monkeypatch)
    db=tmp_path/'demo.sqlite3';db.write_bytes(b'current financial history')
    rollback_release.rollback(NEW,OLD)
    assert (tmp_path/'current').resolve()==tmp_path/'releases'/OLD
    assert db.read_bytes()==b'current financial history'
    assert events==[('systemctl','stop',u.UNIT),('systemctl','start',u.UNIT),('alive',)]


def test_rollback_refuses_stale_expected_release_and_schema_change(tmp_path,monkeypatch):
    _,events=fake_releases(tmp_path,monkeypatch)
    with pytest.raises(RuntimeError,match='mismatch'):rollback_release.rollback('c'*40,OLD)
    (tmp_path/'releases'/OLD/'app/demo_v2/persistence/migrations.py').write_text('different')
    with pytest.raises(RuntimeError,match='Schema'):rollback_release.rollback(NEW,OLD)
    assert events==[]


def test_failed_rollback_restores_current_code_and_keeps_history(tmp_path,monkeypatch):
    u,events=fake_releases(tmp_path,monkeypatch)
    def fail(**kwargs):raise RuntimeError('fake unhealthy target')
    monkeypatch.setattr(u,'wait_alive',fail)
    with pytest.raises(RuntimeError):rollback_release.rollback(NEW,OLD)
    assert (tmp_path/'current').resolve()==tmp_path/'releases'/NEW
    assert events[-2:]==[('systemctl','stop',u.UNIT),('systemctl','start',u.UNIT)]


@pytest.mark.parametrize('component,reason',[('market_availability','NO_MARKETS_WHILE_SCHEDULED'),
                                          ('entry_activity','NO_ENTRIES_WHILE_ELIGIBLE')])
def test_activity_fault_and_recovery_use_existing_opt_in_alert_queue(repository,component,reason):
    worker,now,health,_=service(repository);enable(worker,events=('SYSTEM_FAULT','SYSTEM_RECOVERY'))
    health.record(ComponentHealth(component,HealthState.NOT_READY,reason,False))
    worker.collect();now[0]+=timedelta(seconds=31);worker.collect();worker.collect()
    assert len(queue(worker))==2 and all(q['event']=='SYSTEM_FAULT' for q in queue(worker))
    assert all(reason in q['body'] for q in queue(worker))
    health.record(ComponentHealth(component,HealthState.READY,critical=False))
    worker.collect();now[0]+=timedelta(seconds=11);worker.collect()
    assert len(queue(worker))==4 and sum(q['event']=='SYSTEM_RECOVERY' for q in queue(worker))==2


def test_runtime_missing_markets_alert_respects_enabled_schedule_and_recovers(repository,market,rule,monkeypatch):
    worker=runtime(repository,Providers())
    rules=repository.rules();worker.owner.projection['rules']=rules
    tick=[0.0];monkeypatch.setattr('demo_v2.runtime.time.monotonic',lambda:tick[0])
    for n in range(182):tick[0]=n;worker.check_activity(worker.clock(),rules,[])
    component=next(c for c in worker.health.snapshot().components if c.component=='market_availability')
    assert component.reason=='NO_MARKETS_WHILE_SCHEDULED' and not component.critical
    worker.discovery_at=worker.clock();worker.current={market.definition.key:market.instance_id}
    tick[0]+=1;worker.check_activity(worker.clock(),rules,[market])
    component=next(c for c in worker.health.snapshot().components if c.component=='market_availability')
    assert component.state==HealthState.READY


def test_prepare_only_builds_committed_bundle_and_never_uploads_or_mutates_guest(tmp_path,monkeypatch):
    import json, tarfile
    from demo_v2.deploy.vm import controller
    marker=tmp_path/'marker.json';marker.write_text(json.dumps({'status':'COMPLETE','target':'polymarket-demo-vm',
        'guest_ipv4':'172.31.250.2','host_writer_disabled':True}))
    marker.chmod(0o644)
    monkeypatch.setattr(controller,'TARGET_MARKER',marker)
    # Marker, transport and build inputs are disposable/fake.
    calls=[]
    def ssh(*args,**kwargs):
        calls.append(args)
        if args==('hostname',):return 'polymarket-demo-vm\n'
        if args==('systemd-detect-virt',):return 'kvm\n'
        if args[0]=='readlink':return '/opt/polymarket-demo-v2/releases/'+OLD+'\n'
        raise AssertionError('prepare-only attempted remote mutation')
    def run(*args,**kwargs):
        if args[:2]==('git','rev-parse'):return NEW+'\n'
        if args[:2]==('git','archive'):
            out=Path(next(x.split('=',1)[1] for x in args if x.startswith('--output=')))
            source=tmp_path/'fake-source';(source/'demo_v2/frontend/build').mkdir(parents=True)
            (source/'demo_v2/frontend/build/index.html').write_text('fake')
            (source/'demo_v2/deploy').mkdir(parents=True)
            (source/'demo_v2/deploy/update_release.py').write_text('fake updater')
            with tarfile.open(out,'w') as tar:tar.add(source/'demo_v2',arcname='demo_v2')
        elif 'scripts/build.mjs' not in args:raise AssertionError(args)
    monkeypatch.setattr(controller,'ssh',ssh);monkeypatch.setattr(controller,'run',run)
    real_stat=Path.stat
    # CI can run as an unprivileged user; fake only the marker's root ownership.
    def marker_stat(path,*args,**kwargs):
        result=real_stat(path,*args,**kwargs)
        if path==marker:return SimpleNamespace(st_uid=0,st_mode=result.st_mode)
        return result
    monkeypatch.setattr(Path,'stat',marker_stat)
    wheels=tmp_path/'wheels';wheels.mkdir();(wheels/'fake.whl').write_bytes(b'fake')
    output=tmp_path/'prepared'
    controller.release(SimpleNamespace(sha=NEW,output=output,node=Path('/fake/node'),wheels=wheels,prepare_only=True))
    manifest=json.loads((output/'manifest.json').read_text())
    assert manifest['release_sha']==NEW and manifest['previous_sha']==OLD
    assert (output/'source.tar').exists() and (output/'frontend.tar').exists()
    assert calls==[('hostname',),('systemd-detect-virt',),('readlink','-f','/opt/polymarket-demo-v2/current')]
