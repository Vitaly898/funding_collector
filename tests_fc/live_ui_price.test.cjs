'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createClient}=require('../funding_collector/live_ui/app.js');
const {compactPriceText}=require('../funding_collector/live_ui/ws-prices.js');
const reply=(data,status=200)=>({ok:status===200,status,json:async()=>data});
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};};

test('compatibility price endpoint uses GET and suppresses obsolete 401 before auth reset',async()=>{
 const held=deferred(),calls=[];let current=true;
 const client=createClient({fetch:async(path,options)=>{calls.push([path,options]);return path.includes('/price?')?held.promise:reply({authenticated:true,csrf_token:'synthetic'});}});
 await client.bootstrap();
 const pending=client.price('lighter-core-mainnet','io:ODD',{isCurrent:()=>current});
 current=false;held.resolve(reply({},401));await assert.rejects(pending,/STALE/);
 assert.equal(client.authenticated,true);
 assert.equal(calls[1][0],'/api/live/price?deployment=lighter-core-mainnet&symbol=io%3AODD');
 assert.equal(calls[1][1].method,undefined);
});

test('stale, pending, invalid and failed preview contains only compact dashes, never retained live values',()=>{
 const data={bid:12.3,ask:12.4,observed:100000};
 assert.equal(compactPriceText({status:'ready',data},116000),'Price: — · Spread: —');
 for(const bad of [{...data,bid:0},{...data,ask:NaN},{...data,observed:Infinity},{...data,ask:12.3},{...data,bid:13}])assert.equal(compactPriceText({status:'ready',data:bad},100000),'Price: — · Spread: —');
 for(const status of ['error','pending'])assert.equal(compactPriceText({status,data},100000),'Price: — · Spread: —');
 assert.equal(compactPriceText({status:'idle'}),'');
});
