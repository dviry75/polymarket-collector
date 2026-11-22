import test from 'node:test';
import assert from 'node:assert/strict';
import {pricePaths,escapeHTML} from '../src/research.js';
const row=(second,state='READY',bid='0.4')=>({second,up:{state,bid}});
test('research graph does not interpolate gaps, stale, empty or null samples',()=>{
 const path=pricePaths([row(1),row(2),row(4),row(5,'STALE'),row(6),row(7,'EMPTY'),row(8,'READY',null),row(9)],'up','bid',1,10);
 assert.equal((path.match(/L/g)||[]).length,1);
 assert.equal((path.match(/M/g)||[]).length,4);
});
test('research server labels escape untrusted text',()=>{
 assert.equal(escapeHTML('<script>"&'), '&lt;script&gt;&quot;&amp;');
});
