"""Read-only quality report for an operator-approved pilot, without trading APIs.

python -m demo_v2.research.pilot_report --root <private research directory>
Use after stopping recording. No config/env file is loaded and no files created.
"""
from contextlib import closing
import argparse
import json
from pathlib import Path
import sqlite3


class PilotReport:
    def __init__(self, root):
        self.path=(Path(root).resolve()/'research.sqlite3')

    def _open(self):
        db=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True)
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA cache_size=-1024')
        db.execute('PRAGMA temp_store=MEMORY')
        return db

    def families(self):
        with closing(self._open()) as db:
            rows=db.execute('''SELECT json_extract(c.metadata,'$.asset'),json_extract(c.metadata,'$.timeframe'),
                COUNT(*),MIN(s.second),MAX(s.second),
                SUM(json_extract(s.up,'$.state')='READY'),SUM(json_extract(s.up,'$.state')='EMPTY'),
                SUM(json_extract(s.down,'$.state')='READY'),SUM(json_extract(s.down,'$.state')='EMPTY')
                FROM snapshots s JOIN catalog c USING(instance_id) GROUP BY 1,2 ORDER BY 1,2''')
            for asset,timeframe,count,start,end,up,up_empty,down,down_empty in rows:
                yield dict(asset=asset,timeframe=timeframe,paired_seconds=count,
                    observed_span_seconds=end-start+1,missing_seconds_inside_observed_span=end-start+1-count,
                    up_ready_samples=up,up_empty_samples=up_empty,down_ready_samples=down,down_empty_samples=down_empty,
                    up_ready_fraction=up/count,down_ready_fraction=down/count,
                    up_valid_fraction=(up+up_empty)/count,down_valid_fraction=(down+down_empty)/count)

    def tokens(self):
        # Streaming by the instance primary key; no growing token dictionary.
        with closing(self._open()) as db:
            for key,metadata,up,up_empty,down,down_empty,count in db.execute('''SELECT instance_id,c.metadata,
                SUM(json_extract(s.up,'$.state')='READY'),SUM(json_extract(s.up,'$.state')='EMPTY'),
                SUM(json_extract(s.down,'$.state')='READY'),SUM(json_extract(s.down,'$.state')='EMPTY'),COUNT(*)
                FROM snapshots s JOIN catalog c USING(instance_id) GROUP BY instance_id ORDER BY instance_id'''):
                meta=json.loads(metadata)
                for side,ready,empty in [('UP',up,up_empty),('DOWN',down,down_empty)]:
                    yield dict(instance_id=key,side=side,token_id=meta[side.lower()+'_token_id'],
                               samples=count,ready_samples=ready,empty_samples=empty,ready_fraction=ready/count,valid_fraction=(ready+empty)/count)

    def runs(self):
        with closing(self._open()) as db:
            for key,start,stop,status,metrics in db.execute('SELECT * FROM runs ORDER BY started_at'):
                yield dict(id=key,start=start,stop=stop,status=status,metrics=json.loads(metrics))

    def gaps(self):
        with closing(self._open()) as db:
            for reason,cycles,samples in db.execute('SELECT reason,SUM(cycles),SUM(samples) FROM gaps GROUP BY reason'):
                yield dict(reason=reason,cycles=cycles,samples=samples)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',required=True)
    args=parser.parse_args()
    report=PilotReport(args.root)
    # JSON Lines avoids materializing all historical token IDs.
    for kind in ('families','tokens','runs','gaps'):
        for row in getattr(report,kind)():
            print(json.dumps(dict(kind=kind,**row),ensure_ascii=False))
