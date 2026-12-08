"""Explicit public GET-only compatibility check; never collected by pytest.

No app startup, production DB/config, SMTP, signing or order API access.
PYTHONPATH=.:polymarket-collector python demo_v2/tests/verify_protocol_v2.py --output ...
"""
import argparse
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path

from demo_v2.domain.models import market_definitions
from demo_v2.providers.discovery import GammaDiscovery, GammaResolution, parse_instance
from demo_v2.providers.public_http import PublicHTTP


async def verify():
    gamma=PublicHTTP('https://gamma-api.polymarket.com')
    clob=PublicHTTP('https://clob.polymarket.com')
    report={'observed_at':datetime.now(timezone.utc).isoformat(),'mode':'PUBLIC_GET_ONLY',
            'families':[],'resolutions':[]}
    try:
        provider=GammaDiscovery(gamma)
        found=await provider.discover(market_definitions())
        now=datetime.now(timezone.utc)
        sem=asyncio.Semaphore(3)
        async def family(definition):
            current=[i for i in found if i.definition.key==definition.key and i.starts_at<=now<i.ends_at and i.status=='OPEN']
            row={'family':definition.key,'current_count':len(current),'issue':provider.issues.get(definition.key),'books':[]}
            if len(current)==1:
                i=current[0];row.update(protocol_version=i.protocol_version,external_id=i.external_id)
                for token in (i.up_token_id,i.down_token_id):
                    async with sem:book=await clob.get('/book',params={'token_id':token})
                    row['books'].append({'asset_matches':book.get('asset_id')==token,
                        'condition_matches':book.get('market')==i.condition_id,
                        'bid_levels':len(book.get('bids',[])),'ask_levels':len(book.get('asks',[]))})
            return row
        report['families']=await asyncio.gather(*(family(d) for d in market_definitions()))
        for key in ('BTC-5m','ETH-5m','SOL-15m'):
            i=next(i for i in found if i.definition.key==key)
            events=await gamma.get('/events',params={'series_id':i.definition.family_id,'closed':'true',
                'limit':3,'order':'endDate','ascending':'false','end_date_max':(now-timedelta(minutes=10)).isoformat()})
            for event in events:
                old,metadata=parse_instance(event,i.definition,i.definition.family_id,now)
                evidence=await GammaResolution(gamma).resolve(old)
                report['resolutions'].append({'family':key,'external_id':old.external_id,'protocol_version':old.protocol_version,
                    'resolutionStatus':metadata.get('resolutionStatus'),'umaResolutionStatus':metadata.get('umaResolutionStatus'),
                    'closed':metadata.get('closed'),'verified_resolution':evidence is not None,
                    'winner_is_stored':bool(evidence and evidence.winner_token_id in (old.up_token_id,old.down_token_id))})
                if evidence is not None and old.protocol_version=='v2':break
        report['passed']=(len(report['families'])==21 and all(r['current_count']==1 and
            len(r['books'])==2 and all(b['asset_matches'] and b['condition_matches'] for b in r['books']) for r in report['families'])
            and len(report['resolutions'])>=3 and all(r['verified_resolution'] and r['winner_is_stored'] for r in report['resolutions']))
        return report
    finally:
        await gamma.close();await clob.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=asyncio.run(verify())
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'passed':result['passed'],'families':len(result['families']),'resolutions':len(result['resolutions'])}))
    raise SystemExit(0 if result['passed'] else 1)
