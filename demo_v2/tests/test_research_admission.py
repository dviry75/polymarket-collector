"""Real FIFO lifecycle regressions; no network/production config or data."""
from datetime import datetime,timezone
from types import SimpleNamespace

import pytest

from demo_v2.research.admission import pipeline_pressure
from demo_v2.streams import DecisionStream,ObservationRejected
from demo_v2.tests.conftest import quote


def setup_stream():
    mono=[100.]
    stream=DecisionStream(monotonic=lambda:mono[0],max_queue_delay_seconds=1)
    stream.begin_generation(1)
    runtime=SimpleNamespace(loop_lag_seconds=0,owner=SimpleNamespace(alive=True),streams={'5m':stream})
    return mono,stream,runtime


def test_retired_wakeup_and_historical_delay_are_not_pending_work():
    mono,s,r=setup_stream()
    s.publish(quote())
    mono[0]+=1.1
    import asyncio
    with pytest.raises(ObservationRejected,match='DECISION_QUEUE_DELAY_EXCEEDED'):
        asyncio.run(s.next_observation())
    assert s._queue.qsize()==1 and s.last_queue_delay>1 and not s._published_at
    assert pipeline_pressure(r,1,monotonic=lambda:mono[0])==''
    assert s.reason=='DECISION_QUEUE_DELAY_EXCEEDED' # incident still visible
    s.begin_generation(2)
    s.publish(quote(generation=2))
    assert pipeline_pressure(r,1,monotonic=lambda:mono[0])==''


def test_current_age_is_measured_even_when_previous_delivery_was_fast():
    mono,s,r=setup_stream();s.publish(quote())
    mono[0]+=.51
    assert s.last_queue_delay==0
    assert pipeline_pressure(r,1,monotonic=lambda:mono[0])=='DECISION_QUEUE_AGE'


def test_depth_global_lag_and_dead_owner_remain_protected():
    mono,s,r=setup_stream()
    for n in range(256):s.publish(quote(sequence=n+1))
    assert pipeline_pressure(r,1,monotonic=lambda:mono[0])=='DECISION_QUEUE_DEPTH'
    s.invalidate('TEST_DISCONNECT');r.loop_lag_seconds=.101
    assert pipeline_pressure(r,1)=='EVENT_LOOP_LAG'
    r.loop_lag_seconds=0;r.owner.alive=False
    assert pipeline_pressure(r,1)=='DECISION_OWNER_UNAVAILABLE'


def test_operator_stop_request_is_research_only(tmp_path,monkeypatch):
    from demo_v2.research import recorder as module
    stop=tmp_path/'stop';monkeypatch.setattr(module,'STOP_FILE',stop)
    rec=module.MarketRecorder(module.RecorderConfig(require_cgroup=False))
    stop.touch()
    assert rec.resource_pressure()=='OPERATOR_STOP'
    assert not rec.active


def test_pilot_does_not_resume_after_terminal_stop(tmp_path):
    from demo_v2.research.recorder import RecorderConfig,ResearchStore,MARKER
    root=tmp_path/'data';root.mkdir();(root/'.demo-market-research').write_text(MARKER)
    config=RecorderConfig(root=root,storage_approved=True,require_volume=False,free_floor_bytes=0)
    store=ResearchStore(config);store.close('RESOURCE_PRESSURE',{})
    with pytest.raises(OSError,match='PILOT_REARM_REQUIRED'):
        ResearchStore(config)


def test_actual_backlog_skips_all_capture_then_stops_without_replay(monkeypatch):
    from demo_v2.research.recorder import RecorderConfig,MarketRecorder
    now=[0.]
    rec=MarketRecorder(RecorderConfig(require_cgroup=False),monotonic=lambda:now[0])
    rec.active=True;rec.started=rec.deadline=0
    rec.pipeline_pressure=lambda:'DECISION_QUEUE_DEPTH'
    monkeypatch.setattr('demo_v2.research.recorder.capture',lambda *args:pytest.fail('busy decisions must get the whole cycle'))
    for n in range(3):
        now[0]=n;rec.tick(None,[])
    assert rec.queue.empty() and not rec.active and rec.stop_event.is_set()
    assert rec.reason=='RESOURCE_PRESSURE:DECISION_QUEUE_DEPTH'
    assert rec.metrics['missed_cycles']==2
