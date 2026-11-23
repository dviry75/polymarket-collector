import test from 'node:test';
import assert from 'node:assert/strict';
import {createClient} from '../src/api/client.js';
import {exportFilterSummary,exportStatuses} from '../src/trade_exports.js';

test('export captures shared filters without pagination and uses authenticated idempotent POST',async()=>{
 const calls=[];
 const client=createClient('/demo/api/v1',async(url,options)=>{
  calls.push({url,options});return new Response(JSON.stringify(url.endsWith('/auth/current')?{user:'test',csrf_token:'fake'}:{id:'fake-job'}),{status:200,headers:{'Content-Type':'application/json'}});
 });
 const filters={asset:'ETH',timeframe:'1h',side:'UP',movement_min:'0.00000001',entry_elapsed_max_seconds:'180'};
 await client.current();await client.tradeExports();
 await client.exportTrades('dvir@dvirtechnologies.com',filters,'test-only-request');
 const request=calls.at(-1);
 assert.equal(request.url,'/demo/api/v1/trade-exports');assert.equal(request.options.method,'POST');
 assert.equal(request.options.headers.get('X-Demo-CSRF'),'fake');
 assert.deepEqual(JSON.parse(request.options.body),{recipient:'dvir@dvirtechnologies.com',filters,request_id:'test-only-request'});
});
test('export filter preview escapes values and gives explicit empty-cohort scope',()=>{
 assert(exportFilterSummary({}).includes('כל עסקאות הדמו'));
 const html=exportFilterSummary({rule_id:'<img onerror=alert(1)>',entry_elapsed_min_seconds:'30',movement_measurement:'PERCENT'});
 assert(!html.includes('<img'));assert(html.includes('&lt;img'));assert(html.includes('30'));assert(!html.includes('PERCENT'));
 assert(exportStatuses.SENT.includes('שרת הדואר'));assert(exportStatuses.UNKNOWN.includes('לא תתבצע שליחה חוזרת'));
});

test('research email shares CSRF/idempotency and keeps numeric range without pagination',async()=>{
 const calls=[];const client=createClient('/demo/api/v1',async(url,options)=>{
  calls.push({url,options});return new Response(JSON.stringify(url.endsWith('/auth/current')?{user:'test',csrf_token:'fake'}:{}),{status:200,headers:{'Content-Type':'application/json'}});
 });
 await client.current();await client.researchExports();
 const filters={instance:'BTC_TEST',start:1700000000,end:1700003600};
 await client.exportResearch('dvir@dvirtechnologies.com',filters,'fake-id');
 const call=calls.at(-1);assert.equal(call.url,'/demo/api/v1/research/mail-exports');
 assert.equal(call.options.headers.get('X-Demo-CSRF'),'fake');
 assert.deepEqual(JSON.parse(call.options.body),{recipient:'dvir@dvirtechnologies.com',filters,request_id:'fake-id'});
});
