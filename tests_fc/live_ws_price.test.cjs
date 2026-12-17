'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const prices=require('../funding_collector/live_ui/ws-prices.js');
test('close quote walks full remaining depth and rejects stale or insufficient books',()=>{
 const book={bid:10,ask:11,levels:[[[10,1],[9,2]],[[11,1],[13,2]]],observed:1000};
 assert.equal(prices.closeVwap(book,true,2,2000),12);
 assert.equal(prices.closeVwap(book,false,2,2000),9.5);
 assert.equal(prices.closeVwap(book,false,4,2000),null);
 assert.equal(prices.closeVwap(book,true,1,4001),null);
});
function harness(){
 const sockets=[],events=[],jobs=new Map();let id=0,time=100000;
 class Socket{constructor(url){this.url=url;this.readyState=0;this.sent=[];sockets.push(this);}send(s){this.sent.push(JSON.parse(s));}close(){this.readyState=3;this.closed=true;}open(){this.readyState=1;this.onopen?.();}message(m){this.onmessage?.({data:JSON.stringify(m)});}}
 const client={authenticated:true,generation:1};
 const stream=prices.createPriceStream({client,onChange:(n,s)=>events.push([n,s]),WebSocket:Socket,now:()=>time,setTimer:(f,ms)=>{jobs.set(++id,{f,ms});return id;},clearTimer:i=>jobs.delete(i)});
 return {stream,sockets,events,jobs,client,setTime:t=>time=t,last:n=>events.filter(e=>e[0]===n).at(-1)?.[1]};
}
test('authenticated selected HL snapshot drives compact midpoint and per-venue spread, not HTTP',()=>{
 const h=harness();h.stream.select(0,'hyperliquid-mainnet-native',{symbol:'kPEPE',asset_id:15,supported:true});assert.equal(h.sockets.length,0);
 h.stream.setActive(true);const s=h.sockets[0];assert.equal(s.url,'wss://api.hyperliquid.xyz/ws');s.open();assert.deepEqual(s.sent[0],{method:'subscribe',subscription:{type:'l2Book',coin:'kPEPE'}});
 s.message({channel:'l2Book',data:{coin:'kPEPE',time:100000,levels:[[{px:'9.9995',sz:'1'}],[{px:'10.0005',sz:'2'}]]}});
 assert.equal(prices.compactPriceText(h.last(0),100000),'Price: 10 · Spread: 0,01%');
 h.stream.setActive(false);assert.equal(s.closed,true);assert.deepEqual(s.sent.at(-1),{method:'unsubscribe',subscription:{type:'l2Book',coin:'kPEPE'}});
});
test('Lighter Core and RH have independent endpoints and exact metadata IDs; apply contiguous deltas and zero deletions',()=>{
 for(const [dep,host] of [['core','mainnet.zklighter.elliot.ai'],['rh','api.rh.lighter.xyz']]){
 const h=harness();h.stream.select(0,'lighter-'+dep+'-mainnet',{symbol:'ODD',asset_id:73,supported:true});h.stream.setActive(true);const s=h.sockets[0];assert.equal(s.url,'wss://'+host+'/stream?readonly=true');s.open();assert.deepEqual(s.sent[0],{type:'subscribe',channel:'order_book/73'});
 const message=(type,book)=>s.message({type,channel:'order_book:73',timestamp:100000,order_book:book});
 message('subscribed/order_book',{code:0,nonce:100,offset:900,bids:[{price:'9',size:'1'},{price:'8',size:'1'}],asks:[{price:'11',size:'1'}]});assert.equal(h.last(0).data.bid,9);
 message('update/order_book',{code:0,begin_nonce:100,nonce:102,offset:905,bids:[{price:'9',size:'0'}],asks:[]});assert.equal(h.last(0).data.bid,8);
 message('update/order_book',{code:0,begin_nonce:101,nonce:103,offset:906,bids:[],asks:[]});assert.equal(h.last(0).status,'error');assert.equal(s.closed,true);
 h.stream.reset();assert.equal(h.jobs.size,0);
 }
});
test('Aster V3 public bookTicker uses exact denomination and monotonic complete BBOs',()=>{
 const h=harness();h.stream.select(0,'aster-mainnet',{symbol:'1000PEPEUSDT',asset_id:'99999999999999999999',supported:true});h.stream.setActive(true);const s=h.sockets[0];assert.equal(s.url,'wss://fstream.asterdex.com/ws/1000pepeusdt@bookTicker');s.open();
 const m={e:'bookTicker',s:'1000PEPEUSDT',u:20,E:100000,b:'9',a:'11',B:'1',A:'2'};s.message(m);assert.equal(h.last(0).data.bid,9);s.message({...m,u:19,b:'8'});assert.equal(h.last(0).status,'error');h.stream.reset();
});
test('Extended Starknet depth=1 uses exact public name, not synthetic ID/ordinal, and accepts only ordered snapshots',()=>{
 const h=harness();h.stream.select(0,'extended-mainnet-starknet',{symbol:'ODD-USD',asset_id:'99999999999999999999',supported:true});h.stream.setActive(true);const s=h.sockets[0];assert.equal(s.url,'wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/ODD-USD?depth=1');s.open();
 const m={type:'SNAPSHOT',ts:100000,seq:1,data:{m:'ODD-USD',b:[{p:'9',q:'1'}],a:[{p:'11',q:'1'}]}};s.message(m);assert.equal(h.last(0).data.bid,9);s.message({...m,seq:2,type:'DELTA'});assert.equal(h.last(0).status,'error');h.stream.reset();
});
test('fresh snapshots reject invalid sizes, wrong venue namespace and backwards exchange time',()=>{
 for(const data of [
 {coin:'XRP',time:100000,levels:[[{px:'9',sz:'0'}],[{px:'11',sz:'1'}]]},
 {coin:'XRP',time:99999,levels:[[{px:'9',sz:'1'}],[{px:'11',sz:'1'}]]},
 ]){
 const h=harness();h.stream.select(0,'hyperliquid-mainnet-native',{symbol:'XRP',asset_id:1,supported:true});h.stream.setActive(true);const s=h.sockets[0];s.open();s.message({channel:'l2Book',data:{coin:'XRP',time:100000,levels:[[{px:'9',sz:'1'}],[{px:'11',sz:'1'}]]}});s.message({channel:'l2Book',data});assert.equal(h.last(0).status,'error');h.stream.reset();
 }
 const h=harness();h.stream.select(0,'entropy-mainnet-io',{symbol:'XRP',asset_id:1,supported:true});h.stream.setActive(true);assert.equal(h.sockets.length,0);assert.equal(h.last(0).status,'error');
});
test('spread is concise without rounding tiny positive markets to zero',()=>{
 assert.equal(prices.compactPriceText({status:'ready',data:{bid:29.9995,ask:30.0005,observed:100000}},100000),'Price: 30 · Spread: 0,003333%');
 assert.equal(prices.compactPriceText({status:'ready',data:{bid:0.000000000009,ask:0.000000000011,observed:100000}},100000),'Price: 0,00000000001 · Spread: 20%');
});
test('late frames cannot overwrite switch, hidden, closed, logout or a new auth epoch; sockets and timers disposed',()=>{
 const h=harness();const row={symbol:'io:OAI',asset_id:100001,supported:true};h.stream.select(0,'entropy-mainnet-io',row);h.client.authenticated=false;h.stream.setActive(true);assert.equal(h.sockets.length,0);h.client.authenticated=true;h.stream.setActive(false);h.stream.setActive(true);
 const first=h.sockets[0];first.open();assert.equal(first.sent[0].subscription.coin,'io:OAI');const late=first.onmessage;
 h.stream.select(0,'entropy-mainnet-io',{...row,symbol:'io:NVDA'});assert.equal(first.closed,true);late({data:JSON.stringify({channel:'l2Book',data:{coin:'io:OAI'}})});assert.equal(h.last(0).status,'pending');
 h.stream.setVisible(false);assert.equal(h.sockets[1].closed,true);assert.equal(h.jobs.size,0);h.stream.setVisible(true);const s=h.sockets.at(-1);s.open();h.client.generation++;s.message({channel:'l2Book',data:{coin:'io:NVDA',time:100000,levels:[[{px:'9',sz:'1'}],[{px:'11',sz:'1'}]]}});assert.equal(s.closed,true);assert.equal(h.jobs.size,0);assert.notEqual(h.last(0).status,'ready');h.stream.reset();
});
test('stale or broken books clear values and reconnect with capped backoff and fresh snapshots',()=>{
 const h=harness();h.stream.select(0,'hyperliquid-mainnet-native',{symbol:'XRP',asset_id:1,supported:true});h.stream.setActive(true);
 for(let i=0;i<8;i++){
  const s=h.sockets.at(-1);s.open();s.onerror();assert.equal(h.last(0).status,'error');assert.equal(prices.compactPriceText(h.last(0),100000),'Price: — · Spread: —');
  const [id,j]=[...h.jobs.entries()][0];assert.equal(j.ms,Math.min(30000,1000*2**Math.min(i,5)));h.jobs.delete(id);j.f();
 }
 const s=h.sockets.at(-1);s.open();s.message({channel:'l2Book',data:{coin:'XRP',time:100000,levels:[[{px:'9',sz:'1'}],[{px:'11',sz:'1'}]]}});assert.equal(h.last(0).status,'ready');
 const [id,j]=[...h.jobs.entries()].find(([,v])=>v.ms===15000);h.jobs.delete(id);h.setTime(115001);j.f();assert.equal(h.last(0).status,'error');assert.equal(s.closed,true);h.stream.reset();assert.equal(h.jobs.size,0);
});
test('recorded real public snapshots from all six deployment endpoints decode without alternate-venue fallback',()=>{
 const rows=require('./fixtures/public_ws_snapshots.json').deployments;assert.equal(rows.length,6);
 for(const row of rows){
  const h=harness();h.stream.select(0,row.deployment,row.selected);h.stream.setActive(true);const s=h.sockets[0];s.open();
  for(const m of row.frames){h.setTime(m.timestamp||m.ts||m.E||m.data?.time||100000);s.message(m);}
  assert.equal(h.last(0).status,'ready',row.deployment);assert.match(prices.compactPriceText(h.last(0),h.last(0).data.observed),/^Price: [^—]+ · Spread: [^—]+%$/);h.stream.reset();
 }
});
test('a queued reconnect never opens a socket in a later authentication epoch',()=>{
 const h=harness();h.stream.select(0,'hyperliquid-mainnet-native',{symbol:'XRP',asset_id:1,supported:true});h.stream.setActive(true);const s=h.sockets[0];s.open();s.onerror();h.client.generation++;
 const [id,j]=[...h.jobs.entries()][0];h.jobs.delete(id);j.f();assert.equal(h.sockets.length,1);assert.equal(h.jobs.size,0);h.stream.reset();
});
test('Lighter application ping gets pong without refreshing a stale book',()=>{
 const h=harness();h.stream.select(0,'lighter-rh-mainnet',{symbol:'HYPE',asset_id:2,supported:true});h.stream.setActive(true);const s=h.sockets[0];s.open();const before=h.jobs.size;s.message({type:'ping'});assert.deepEqual(s.sent.at(-1),{type:'pong'});assert.equal(h.jobs.size,before);assert.equal(h.last(0).status,'pending');h.stream.reset();
});
test('freshness deadline is exchange event time, not an extra fifteen seconds after receipt',()=>{
 const h=harness();h.stream.select(0,'hyperliquid-mainnet-native',{symbol:'XRP',asset_id:1,supported:true});h.stream.setActive(true);const s=h.sockets[0];s.open();h.setTime(114000);s.message({channel:'l2Book',data:{coin:'XRP',time:100000,levels:[[{px:'9',sz:'1'}],[{px:'11',sz:'1'}]]}});assert.equal(h.last(0).data.observed,100000);assert.ok([...h.jobs.values()].some(j=>j.ms===1000));h.stream.reset();
});
module.exports={harness};
