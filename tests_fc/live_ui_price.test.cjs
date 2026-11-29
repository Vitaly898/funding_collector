'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createClient,createPricePoller,priceText}=require('../funding_collector/live_ui/app.js');
const reply=(data,status=200)=>({ok:status===200,status,json:async()=>data});
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};};
const flush=()=>new Promise(r=>setImmediate(r));
const row=(symbol='ODD')=>({deployment:'lighter-core-mainnet',symbol,asset_id:7,bid:'12.30',ask:'12.40',observed_at:100,max_age_seconds:60});

test('price uses GET and suppresses obsolete 401 before auth reset',async()=>{
 const held=deferred(),calls=[];let current=true;
 const client=createClient({fetch:async(path,options)=>{calls.push([path,options]);return path.includes('/price?')?held.promise:reply({authenticated:true,csrf_token:'synthetic'});}});
 await client.bootstrap();
 const pending=client.price('lighter-core-mainnet','io:ODD',{isCurrent:()=>current});
 current=false;held.resolve(reply({},401));await assert.rejects(pending,/STALE/);
 assert.equal(client.authenticated,true);
 assert.equal(calls[1][0],'/api/live/price?deployment=lighter-core-mainnet&symbol=io%3AODD');
 assert.equal(calls[1][1].method,undefined);
});

test('independent nonoverlapping polling, switch/close fencing and visibility resume',async()=>{
 const calls=[],events=[],timers=new Map();let next=0;
 const client={generation:1,authenticated:true,price(dep,symbol,options){const d=deferred();calls.push({dep,symbol,options,...d});return d.promise;}};
 const poll=createPricePoller({client,onChange:(n,state)=>events.push([n,state]),now:()=>100000,setTimer:(fn,ms)=>{timers.set(++next,{fn,ms});return next;},clearTimer:id=>timers.delete(id)});
 poll.select(0,'lighter-core-mainnet','ODD',true);assert.equal(calls.length,0);
 poll.setActive(true);assert.equal(calls.length,1);assert.equal(events.filter(([n])=>n===0).at(-1)[1].status,'pending');
 poll.select(1,'lighter-rh-mainnet','OTHER',true);assert.equal(calls.length,2);
 calls[0].resolve(row());calls[1].resolve({...row('OTHER'),deployment:'lighter-rh-mainnet'});await flush();
 assert.equal(events.at(-1)[1].status,'ready');assert.equal(timers.size,2);
 const [id,job]=[...timers.entries()][0];assert.equal(job.ms,5000);timers.delete(id);job.fn();assert.equal(calls.length,3);
 poll.select(0,'lighter-core-mainnet','NEW',true);assert.equal(calls[2].options.signal.aborted,true);
 calls[2].resolve(row());await flush();assert.notEqual(events.at(-1)[1].data?.symbol,'ODD');
 poll.setVisible(false);assert.equal(timers.size,0);assert.equal(calls.at(-1).options.signal.aborted,true);
 poll.setVisible(true);assert.equal(calls.at(-1).symbol,'OTHER');
 poll.setActive(false);const count=calls.length;calls.at(-1).resolve(row());await flush();assert.equal(calls.length,count);
 assert.equal(events.at(-1)[1].status,'idle');
});

test('stale/invalid prices never display zero or live data; timestamp retained',()=>{
 assert.match(priceText({status:'ready',data:row()},100000),/Бид.*12.30.*Аск.*12.40/);
 assert.match(priceText({status:'ready',data:row()},161000),/Устарело\/нет свежей цены/);
 for(const data of [{...row(),bid:'0'},{...row(),ask:'NaN'},{...row(),observed_at:Infinity}])assert.match(priceText({status:'ready',data},100000),/нет свежей цены/);
 assert.match(priceText({status:'error',data:row()},100000),/Устарело\/нет свежей цены/);
});
