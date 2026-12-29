'use strict';
(function(root){
const MAX_AGE=15000;
function validBook(data,now){return !!data&&Number.isFinite(data.bid)&&Number.isFinite(data.ask)&&data.bid>0&&data.ask>data.bid&&Number.isFinite(data.observed)&&now>=data.observed&&now-data.observed<=MAX_AGE;}
function compactPriceText(state,now=Date.now()){
 if(state.status==='idle')return '';
 if(state.status!=='ready'||!validBook(state.data,now))return 'Price: — · Spread: —';
 const {bid,ask}=state.data,mid=bid+(ask-bid)/2;
 const fmt=(n,digits)=>new Intl.NumberFormat('ru-RU',{maximumSignificantDigits:digits,useGrouping:false}).format(n);
 return 'Price: '+fmt(mid,10)+' · Spread: '+fmt((ask-bid)/mid*100,4)+'%';
}
function protocol(deployment,row){
 const symbol=row.symbol;
 if(typeof symbol!=='string'||! /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/.test(symbol)||row.asset_id===undefined)throw Error('metadata scope');
 if(deployment==='hyperliquid-mainnet-native'||deployment==='entropy-mainnet-io'){
  if(deployment==='entropy-mainnet-io'?!symbol.startsWith('io:'):symbol.includes(':'))throw Error('namespace');
  let timestamp=-1;
  const subscription={type:'l2Book',coin:symbol};
  return {url:'wss://api.hyperliquid.xyz/ws',subscribe:{method:'subscribe',subscription},unsubscribe:{method:'unsubscribe',subscription},ping:{method:'ping'},read(m){
   if(m.channel!=='l2Book')return null;
   if(m.data.coin!==symbol||m.data.time<timestamp)throw Error('scope/time');
   const bid=m.data.levels[0][0],ask=m.data.levels[1][0];
   if(![bid.sz,ask.sz].every(x=>Number.isFinite(Number(x))&&Number(x)>0))throw Error('size');
    timestamp=m.data.time;return {bid:Number(bid.px),ask:Number(ask.px),event:m.data.time,
     levels:()=>m.data.levels.map(side=>side.map(x=>[Number(x.px),Number(x.sz)]))};
  }};
 }
 if(['lighter-core-mainnet','lighter-rh-mainnet'].includes(deployment)){
  if(!Number.isSafeInteger(row.asset_id)||row.asset_id<0)throw Error('market index');
  const channel='order_book/'+row.asset_id,response='order_book:'+row.asset_id;
  let nonce=null,offset=null;const bids=new Map(),asks=new Map();
  function apply(map,levels){if(!Array.isArray(levels))throw Error('levels');for(const x of levels){const p=Number(x.price),q=Number(x.size);if(!Number.isFinite(p)||p<=0||!Number.isFinite(q)||q<0)throw Error('level');if(q===0)map.delete(p);else map.set(p,q);}if(map.size>100000)throw Error('book limit');}
  return {url:'wss://'+(deployment==='lighter-core-mainnet'?'mainnet.zklighter.elliot.ai':'api.rh.lighter.xyz')+'/stream?readonly=true',subscribe:{type:'subscribe',channel},unsubscribe:{type:'unsubscribe',channel},ping:{type:'ping'},reply:m=>m.type==='ping'?{type:'pong'}:null,read(m){
   if(!['subscribed/order_book','update/order_book'].includes(m.type))return null;
   if(m.channel!==response)throw Error('scope');const b=m.order_book;
   if(b.code!==0||!Number.isSafeInteger(b.nonce)||!Number.isSafeInteger(b.offset))throw Error('sequence');
   if(m.type==='subscribed/order_book'){bids.clear();asks.clear();}
   else if(nonce===null||b.begin_nonce!==nonce||b.nonce<nonce||b.offset<=offset)throw Error('gap');
   apply(bids,b.bids);apply(asks,b.asks);nonce=b.nonce;offset=b.offset;
    return {bid:Math.max(...bids.keys()),ask:Math.min(...asks.keys()),event:m.timestamp,
     levels:()=>[[...bids].sort((a,b)=>b[0]-a[0]),[...asks].sort((a,b)=>a[0]-b[0])]};
  }};
 }
 if(deployment==='aster-mainnet'){
  let sequence=-1;
  return {url:'wss://fstream.asterdex.com/ws/'+symbol.toLowerCase()+'@bookTicker',read(m){
   if(m.e!=='bookTicker')return null;
   if(m.s!==symbol||!Number.isSafeInteger(m.u)||m.u<=sequence||!(Number(m.B)>0)||!(Number(m.A)>0))throw Error('BBO scope/sequence');
    sequence=m.u;return {bid:Number(m.b),ask:Number(m.a),event:m.E,levels:()=>[[[Number(m.b),Number(m.B)]],[[Number(m.a),Number(m.A)]]]};
  }};
 }
 if(deployment==='extended-mainnet-starknet'){
  let sequence=null;
  return {url:'wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/'+encodeURIComponent(symbol)+'?depth=1',read(m){
   if(!m.data)return null;
   if(m.type!=='SNAPSHOT'||m.data.m!==symbol||!Number.isSafeInteger(m.seq)||(sequence!==null&&m.seq!==sequence+1))throw Error('snapshot sequence');
   const b=m.data.b,a=m.data.a;if(b.length!==1||a.length!==1||!(Number(b[0].q)>0)||!(Number(a[0].q)>0))throw Error('BBO');
    sequence=m.seq;return {bid:Number(b[0].p),ask:Number(a[0].p),event:m.ts,levels:()=>[[[Number(b[0].p),Number(b[0].q)]],[[Number(a[0].p),Number(a[0].q)]]]};
  }};
 }
 throw Error('unsupported');
}
function createPriceStream({client,onChange,depth=false,WebSocket:Socket=root.WebSocket,now=Date.now,setTimer=setTimeout,clearTimer=clearTimeout}){
 let active=false,visible=true;const legs=[{},{}];
 const eligible=l=>active&&visible&&client.authenticated&&l.row?.supported===true;
 function emit(n,state){onChange(n,state);}
 function cancel(l){l.version=(l.version||0)+1;for(const k of ['retry','stale','ping']){clearTimer(l[k]);l[k]=null;}const s=l.socket;l.socket=null;if(s){try{if(s.readyState===1&&l.protocol.unsubscribe)s.send(JSON.stringify(l.protocol.unsubscribe));}catch{}s.onopen=s.onmessage=s.onclose=s.onerror=null;s.close();}}
  function connect(n){
   const l=legs[n];if(!eligible(l))return;
   const version=l.version,epoch=client.generation;let s;
   if(['evedex-arbitrum-one','binance-usdm-mainnet','bybit-linear-mainnet'].includes(l.deployment)){
    const current=()=>l.version===version&&client.generation===epoch&&eligible(l);
    const refresh=async()=>{
     try{
      const row=await client.price(l.deployment,l.row.symbol);
      if(!current())return;
      const data={bid:Number(row.bid),ask:Number(row.ask),observed:row.observed_at*1000};
      if(row.deployment!==l.deployment||row.symbol!==l.row.symbol||String(row.asset_id)!==String(l.row.asset_id)||!validBook(data,now()))throw Error('invalid quote');
      emit(n,{status:'ready',data});
     }catch{if(current())emit(n,{status:'error'});}
     if(current())l.retry=setTimer(refresh,10000);
    };
    emit(n,{status:'pending'});refresh();return;
   }
  const current=()=>{if(l.socket!==s||l.version!==version)return false;if(client.generation!==epoch||!eligible(l)){cancel(l);emit(n,{status:'idle'});return false;}return true;};
  const failed=()=>{if(!current())return;cancel(l);emit(n,{status:'error'});if(eligible(l)&&epoch===client.generation){const delay=Math.min(30000,1000*2**Math.min(l.attempt||0,5));l.attempt=(l.attempt||0)+1;l.retry=setTimer(()=>{l.retry=null;if(epoch===client.generation&&eligible(l))connect(n);},delay);}};
  emit(n,{status:'pending'});
  try{l.protocol=protocol(l.deployment,l.row);s=new Socket(l.protocol.url);l.socket=s;
   l.stale=setTimer(failed,MAX_AGE);
   s.onopen=()=>{if(!current())return;if(l.protocol.subscribe)s.send(JSON.stringify(l.protocol.subscribe));const ping=()=>{if(!current())return;if(l.protocol.ping)s.send(JSON.stringify(l.protocol.ping));l.ping=setTimer(ping,30000);};l.ping=setTimer(ping,30000);};
   s.onmessage=e=>{if(!current())return;try{const m=JSON.parse(e.data);if(m.error)throw Error('exchange');const reply=l.protocol.reply?.(m);if(reply)s.send(JSON.stringify(reply));const d=l.protocol.read(m);if(!d)return;const t=now();if(!Number.isFinite(d.event)||t-d.event>MAX_AGE||d.event>t+5000)throw Error('stale');const data={bid:d.bid,ask:d.ask,observed:Math.min(t,d.event)};if(!validBook(data,t))throw Error('book');if(depth)data.levels=d.levels();l.attempt=0;clearTimer(l.stale);l.stale=setTimer(failed,Math.max(1,MAX_AGE-(t-data.observed)));emit(n,{status:'ready',data});}catch{failed();}};
   s.onclose=s.onerror=failed;
  }catch{emit(n,{status:'error'});}
 }
 function restart(n){const l=legs[n];cancel(l);l.attempt=0;emit(n,{status:'idle'});connect(n);}
 return {select(n,deployment,row){Object.assign(legs[n],{deployment,row});restart(n);},setActive(v){if(active===v)return;active=v;legs.forEach((_,n)=>restart(n));},setVisible(v){if(visible===v)return;visible=v;legs.forEach((_,n)=>restart(n));},reset(){active=false;legs.forEach((l,n)=>{cancel(l);l.row=null;emit(n,{status:'idle'});});}};
}
 function closeVwap(book,buy,quantity,now=Date.now()){
  if(!(quantity>0)||!validBook(book,now)||now-book.observed>3000)return null;
  let left=quantity,notional=0;
  for(const [price,size] of book.levels?.[buy?1:0]||[]){
   if(!Number.isFinite(price)||!Number.isFinite(size)||price<=0||size<=0)return null;
   const take=Math.min(left,size);notional+=price*take;left-=take;
   if(left<=Number.EPSILON*quantity)return notional/quantity;
  }
  return null;
 }
 const api={createPriceStream,compactPriceText,closeVwap};
if(typeof module!=='undefined'&&module.exports)module.exports=api;else root.FundingPrices=api;
})(typeof globalThis!=='undefined'?globalThis:this);
