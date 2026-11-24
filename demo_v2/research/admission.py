"""Current decision backlog, independent of retired generation diagnostics.

No decision stream mutation. A retired queue contains a None wakeup sentinel,
while last_queue_delay deliberately remains historical for the incident UI.
Neither is outstanding decision work. _published_at tracks only current queued
observations and is read without yielding on the owning event loop.
"""
import time


def pipeline_pressure(runtime, max_queue_delay, *, monotonic=time.monotonic):
    if runtime.loop_lag_seconds > 0.1:
        return 'EVENT_LOOP_LAG'
    if not runtime.owner.alive:
        return 'DECISION_OWNER_UNAVAILABLE'
    now = monotonic()
    for stream in runtime.streams.values():
        pending = stream._published_at
        if len(pending) >= 256:
            return 'DECISION_QUEUE_DEPTH'
        if pending and now - min(pending.values()) > max_queue_delay / 2:
            return 'DECISION_QUEUE_AGE'
    return ''
