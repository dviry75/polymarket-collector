"""Isolated root-control validation and warmed-app lifecycle regressions."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest

from demo_v2.app import create_app
from demo_v2.research.control import ResearchControl, validate_request
from demo_v2.research.recorder import MarketRecorder
from test_api import app_for, login, PREFIX
from test_app_isolation import running_client
from test_market_recorder import config

IDENTITY = {'pid': 123, 'process_start_ticks': 456, 'boot_id': '00000000-0000-0000-0000-000000000001'}


def request(action='START', **values):
    return dict(version=1, request_id=uuid4().hex, action=action, issued_monotonic=100., **IDENTITY) | values


def metadata(**values):
    return SimpleNamespace(**(dict(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_nlink=1) | values))


def test_request_requires_root_regular_file_single_link_and_safe_mode():
    raw = json.dumps(request()).encode()
    assert validate_request(raw, metadata(), IDENTITY, 101)['action'] == 'START'
    for changes in ({'st_uid': 1000}, {'st_nlink': 2}, {'st_mode': stat.S_IFREG | 0o666},
                    {'st_mode': stat.S_IFLNK | 0o777}, {'st_mode': stat.S_IFIFO | 0o644}):
        with pytest.raises(ValueError):
            validate_request(raw, metadata(**changes), IDENTITY, 101)


@pytest.mark.parametrize('changes', [
    {'pid': 124}, {'pid': True}, {'process_start_ticks': 457}, {'boot_id': 'another-boot'},
    {'issued_monotonic': 69.9}, {'issued_monotonic': 101.1}, {'issued_monotonic': float('nan')},
    {'version': True}, {'action': 'RESTART'}, {'request_id': 'invalid'}, {'extra': 'not allowed'},
])
def test_stale_replayed_changed_process_or_extra_fields_cannot_start(changes):
    with pytest.raises((ValueError, TypeError)):
        validate_request(json.dumps(request(**changes)).encode(), metadata(), IDENTITY, 101)


def test_duplicate_fields_and_oversized_requests_are_rejected():
    raw = json.dumps(request())[:-1]+',"action":"STOP"}'
    with pytest.raises(ValueError):
        validate_request(raw.encode(), metadata(), IDENTITY, 101)
    with pytest.raises(ValueError):
        validate_request(b' ' * 2049, metadata(), IDENTITY, 101)


def test_untrusted_file_symlink_fifo_or_oversize_never_calls_start(config, tmp_path):
    rec = MarketRecorder(replace(config, enabled=False))
    path = tmp_path/'control';control = ResearchControl(rec, lambda: pytest.fail('started'), path=path)
    path.write_text(json.dumps(request()))
    control.poll_once()  # ordinary test UID is deliberately not trusted root
    assert control.result == 'INVALID_OR_UNTRUSTED_REQUEST' and not control.claimed
    path.unlink();path.symlink_to(tmp_path/'target');control.poll_once()
    assert not control.claimed
    path.unlink();__import__('os').mkfifo(path);control.poll_once()
    assert not control.claimed


def test_start_checks_native_memory_guards_and_is_one_attempt_even_after_rejection(config):
    rec = MarketRecorder(replace(config, enabled=False))
    rec.resource_snapshot = lambda: dict(sampled_at=datetime.now(timezone.utc),
        host={'ram_percent': 50, 'cpu_percent': 10}, process={'rss_bytes': 1000},
        cgroup={'state': 'AVAILABLE', 'memory_current_bytes': 1, 'memory_high_bytes': 640*1024**2,
                'memory_max_bytes': 768*1024**2, 'memory_events_delta': {'high': 1}})
    rec.config = replace(rec.config, require_cgroup=True)
    control = ResearchControl(rec, lambda: pytest.fail('memory guard bypassed'))
    control.handle(request())
    assert control.result == 'START_REJECTED_RESOURCE:CGROUP_MEMORY_EVENT' and not rec.config.enabled
    rec.resource_snapshot = lambda: None
    control.handle(request())
    assert control.result == 'START_REJECTED_ALREADY_ATTEMPTED_OR_STOPPED'


def test_trusted_pid_bound_file_is_consumed_once_and_stop_is_independent(config,tmp_path,monkeypatch):
    from demo_v2.research import control as module
    path=tmp_path/'control';path.write_text(json.dumps(request()));path.chmod(0o644)
    starts=[];rec=MarketRecorder(replace(config,enabled=False));rec.resource_pressure=lambda:''
    controller=ResearchControl(rec,lambda:starts.append(True),path=path,identity=IDENTITY,monotonic=lambda:101.)
    original_lstat=Path.lstat;original_fstat=module.os.fstat
    def rooted(value):
        names=('st_mode','st_nlink','st_dev','st_ino','st_mtime_ns','st_size')
        return SimpleNamespace(st_uid=0,**{k:getattr(value,k) for k in names})
    monkeypatch.setattr(Path,'lstat',lambda self:rooted(original_lstat(self)) if self==path else original_lstat(self))
    monkeypatch.setattr(module.os,'fstat',lambda fd:rooted(original_fstat(fd)))
    controller.poll_once();controller.poll_once()
    assert starts==[True] and controller.result=='START_REQUESTED'
    path.write_text(json.dumps(request('STOP')));controller.poll_once()
    assert rec.stop_event.is_set() and controller.result=='STOP_REQUESTED'


def test_duplicate_start_stop_and_safety_latch_never_rearm(config):
    rec = MarketRecorder(replace(config, enabled=False));rec.resource_pressure = lambda: ''
    starts=[];control=ResearchControl(rec,lambda:starts.append(True))
    command=request();control.handle(command);control.handle(command);control.handle(request())
    assert len(starts)==1 and rec.config.enabled
    control.handle(request('STOP'))
    assert rec.stop_event.is_set() and rec.reason=='OPERATOR_STOP'
    control.handle(request())
    assert len(starts)==1 and control.result=='START_REJECTED_ALREADY_ATTEMPTED_OR_STOPPED'


def test_stopped_recorder_cannot_start_after_new_controller_or_unapproved_config(config):
    rec=MarketRecorder(replace(config,enabled=False));rec.stop('RESOURCE_PRESSURE:CGROUP_HEADROOM')
    control=ResearchControl(rec,lambda:pytest.fail('rearmed'))
    control.handle(request());assert control.result=='START_REJECTED_ALREADY_ATTEMPTED_OR_STOPPED'
    for cfg in (replace(config,enabled=False,pilot=False),replace(config,enabled=False,storage_approved=False)):
        rec=MarketRecorder(cfg);control=ResearchControl(rec,lambda:pytest.fail('unapproved start'))
        control.handle(request());assert control.result=='START_REJECTED_PILOT_STORAGE_NOT_APPROVED'


def test_warmed_runtime_starts_and_stops_only_recorder_and_readers_follow(config,tmp_path):
    original=app_for(tmp_path/'demo-app')
    app=create_app(replace(original.state.config,research=replace(config,enabled=False)))
    runtime=app.state.runtime
    runtime.recorder.resource_pressure=lambda:''
    async def run():
        async with running_client(app) as client:
            await login(client)
            pid=runtime.owner.process.pid
            assert runtime._research_task is None and not (config.root/'research.sqlite3').exists()
            before=runtime.repository.positions()
            runtime.research_control.handle(request())
            deadline=asyncio.get_running_loop().time()+3
            while not runtime.recorder.active and asyncio.get_running_loop().time()<deadline:
                await asyncio.sleep(.01)
            assert runtime.recorder.active and (config.root/'research.sqlite3').exists()
            status=(await client.get(PREFIX+'/research/status')).json()
            assert status['state']=='ACTIVE' and status['control']['start_attempted']
            assert status['durable']['available'] and status['live']['configured_enabled']
            runtime.research_control.handle(request('STOP'))
            await runtime._research_task
            await runtime.recorder.close()
            assert not runtime.recorder.active and runtime.owner.alive and runtime.owner.process.pid==pid
            assert runtime.repository.positions()==before
            assert (await client.get('/health')).status_code==200
            runtime.research_control.handle(request())
            assert runtime.research_control.result=='START_REJECTED_ALREADY_ATTEMPTED_OR_STOPPED'
    asyncio.run(run())
