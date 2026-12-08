"""Explicit code-only DEMO rollback to an existing schema-compatible release.

Use the same updater lock; keep the current DB/ledger/history. Never restore DB.
Run only after operator authorization, using the new release's venv and PYTHONPATH.
"""
import argparse
import fcntl
import os
import re

from demo_v2.deploy import update_release as updater


def rollback(expected_current, target_sha):
    if os.geteuid()!=0:raise PermissionError('Guest administrator required')
    if not all(re.fullmatch(r'[a-f0-9]{40}', x) for x in (expected_current,target_sha)) or expected_current==target_sha:
        raise ValueError('Invalid rollback release identity')
    root=updater.ROOT;current=root/'releases'/expected_current;target=root/'releases'/target_sha
    if (root/'current').resolve()!=current or not current.is_dir() or not target.is_dir():
        raise RuntimeError('Rollback release/current mismatch')
    for release in (current,target):
        for part in ('app/demo_v2/app.py','venv/bin/python','frontend/demo/index.html'):
            if not (release/part).is_file():raise RuntimeError('Incomplete release')
    schema='app/demo_v2/persistence/migrations.py'
    if updater.digest(current/schema)!=updater.digest(target/schema):
        raise RuntimeError('Schema mismatch; rollback refused')
    if updater.property_value('ActiveState')!='active' or updater.property_value('User')!='polymarket-demo-v2':
        raise RuntimeError('Unexpected DEMO service state/identity')
    updater.run('systemctl','stop',updater.UNIT)
    if updater.property_value('MainPID')!='0' or updater.property_value('Result')!='success':
        raise RuntimeError('DEMO did not stop cleanly')
    try:
        if (root/'current').resolve()!=current:raise RuntimeError('Concurrent release change')
        updater.promote(target)
        updater.run('systemctl','start',updater.UNIT)
        updater.wait_alive(timeout=180)
    except BaseException:
        updater.run('systemctl','stop',updater.UNIT)
        updater.promote(current)
        updater.run('systemctl','start',updater.UNIT)
        raise
    print('DEMO_CODE_ROLLBACK_COMPLETE '+target_sha)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-current',required=True);parser.add_argument('--target',required=True)
    args=parser.parse_args()
    with open('/run/lock/polymarket-demo-v2-deploy.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        rollback(args.expected_current,args.target)


if __name__=='__main__':main()
