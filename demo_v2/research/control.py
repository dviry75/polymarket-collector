"""Root-issued, process-bound pilot control; no web write endpoint or restart.

Only a fresh, immutable root-owned local request can start the warmed recorder.
One START attempt per app process, including rejected/safety-stopped attempts.
The recorder's existing resource/storage guards remain authoritative.
"""
import asyncio
from collections import deque
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import stat
import time
from uuid import UUID

CONTROL_FILE = Path('/run/polymarket-demo-research.control')
MAX_REQUEST_BYTES = 2048
REQUEST_FIELDS = {'version', 'request_id', 'action', 'pid', 'process_start_ticks',
                  'boot_id', 'issued_monotonic'}


def process_identity():
    return {'pid': os.getpid(),
            'process_start_ticks': int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]),
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('DUPLICATE_CONTROL_FIELD')
        result[key] = value
    return result


def validate_request(raw, metadata, identity, now):
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_nlink != 1
            or metadata.st_mode & 0o022 or not 0 < len(raw) <= MAX_REQUEST_BYTES):
        raise ValueError('UNTRUSTED_CONTROL_FILE')
    value = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(value, dict) or set(value) != REQUEST_FIELDS:
        raise ValueError('INVALID_CONTROL_FIELDS')
    if type(value['version']) is not int or value['version'] != 1 or value['action'] not in ('START', 'STOP'):
        raise ValueError('INVALID_CONTROL_ACTION')
    if (not isinstance(value['request_id'], str) or UUID(value['request_id']).hex != value['request_id']
            or type(value['pid']) is not int or type(value['process_start_ticks']) is not int):
        raise ValueError('INVALID_CONTROL_IDENTITY')
    if any(value[key] != identity[key] for key in ('pid', 'process_start_ticks', 'boot_id')):
        raise ValueError('CONTROL_PROCESS_CHANGED')
    stamp = value['issued_monotonic']
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= now-stamp <= 30:
        raise ValueError('CONTROL_REQUEST_EXPIRED')
    return value


class ResearchControl:
    def __init__(self, recorder, start, *, path=CONTROL_FILE, identity=None, monotonic=time.monotonic):
        self.recorder, self.start, self.path = recorder, start, Path(path)
        self.identity = process_identity() if identity is None else identity
        self.monotonic = monotonic
        self.claimed = recorder.config.enabled
        self.seen = deque(maxlen=64)
        self.signature = None
        self.last_request_id = None
        self.result = 'IDLE'

    def status(self):
        return {'available': True, 'start_attempted': self.claimed,
                'last_request_id': self.last_request_id, 'result': self.result}

    def handle(self, request):
        if request['request_id'] in self.seen:
            return
        self.seen.append(request['request_id'])
        self.last_request_id = request['request_id']
        if request['action'] == 'STOP':
            self.recorder.stop('OPERATOR_STOP')
            self.result = 'STOP_REQUESTED'
            return
        if self.claimed or self.recorder.stop_event.is_set() or self.recorder.reason != 'OFF':
            self.result = 'START_REJECTED_ALREADY_ATTEMPTED_OR_STOPPED'
            return
        self.claimed = True
        cfg = self.recorder.config
        if not cfg.pilot or not cfg.storage_approved or cfg.root is None:
            self.result = 'START_REJECTED_PILOT_STORAGE_NOT_APPROVED'
            return
        if self.recorder.active or self.recorder.thread is not None or not self.recorder.queue.empty():
            self.result = 'START_REJECTED_WRITER_ALREADY_PRESENT'
            return
        pressure = self.recorder.resource_pressure()
        if pressure:
            self.result = 'START_REJECTED_RESOURCE:'+pressure
            return
        # Keep the same recorder object, callbacks, readers and export fences.
        # Only its in-memory opt-in changes; private disk env stays OFF.
        self.recorder.config = replace(cfg, enabled=True)
        try:
            self.start()
            self.result = 'START_REQUESTED'
        except Exception:
            self.recorder.stop('CONTROL_START_FAILED')
            self.result = 'START_FAILED'

    def poll_once(self):
        try:
            metadata = self.path.lstat()
            signature = (metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size)
            if signature == self.signature:
                return
            self.signature = signature
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_nlink != 1
                    or metadata.st_mode & 0o022 or not 0 < metadata.st_size <= MAX_REQUEST_BYTES):
                raise ValueError('UNTRUSTED_CONTROL_FILE')
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, 'rb') as source:
                current = os.fstat(source.fileno())
                if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
                    raise ValueError('CONTROL_FILE_REPLACED')
                if (not stat.S_ISREG(current.st_mode) or current.st_uid != 0 or current.st_nlink != 1
                        or current.st_mode & 0o022 or not 0 < current.st_size <= MAX_REQUEST_BYTES):
                    raise ValueError('UNTRUSTED_CONTROL_FILE')
                raw = source.read(MAX_REQUEST_BYTES+1)
            self.handle(validate_request(raw, current, self.identity, self.monotonic()))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError):
            self.result = 'INVALID_OR_UNTRUSTED_REQUEST'

    async def run(self):
        while True:
            self.poll_once()
            await asyncio.sleep(.5)
