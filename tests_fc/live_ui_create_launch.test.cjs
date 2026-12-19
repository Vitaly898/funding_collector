'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {buildSimpleConfig,createAndLaunch}=require('../funding_collector/live_ui/app.js');

const common={id:'draft',quantity:'.02',per_order_step:'.01',side:'sell',history_entry_pct:'-0,05',history_exit_pct:'-0.125',
 max_notional:'1',max_slippage_bps:'1',lifetime:60,poll_seconds:1,leverage:'2'};
const identities=[{deployment:'aster-mainnet'},{deployment:'extended-mainnet-starknet'}];
const quote={legs:[{symbol:'BTCUSDT',asset_id:1},{symbol:'BTC-USD',asset_id:8}]};
test('points mode ignores chart targets and preserves maker and hedge selection',()=>{
 const config=buildSimpleConfig({...common,farm_mode:'points',history_entry_pct:'',history_exit_pct:''},identities,quote);
 assert.equal(config.intent.stepwise.pricing_rule,'POINTS_V1');
 assert.equal(config.intent.stepwise.entry_target_bps,undefined);
 assert.equal(config.intent.stepwise.exit_target_bps,undefined);
 assert.deepEqual(config.legs.map(l=>l.identity),identities);
 assert.equal(config.legs[1].fee_rate_cap,'0.0005');
});
test('both chart targets become exact scoped strategy terms, without a time-based price relaxation',()=>{
 const config=buildSimpleConfig(common,identities,quote,['','.001']);
 assert.equal(config.intent.stepwise.entry_target_bps,'-5');
 assert.equal(config.intent.stepwise.wait_until_stopped,true);
 assert.equal(config.intent.stepwise.exit_target_bps,'-12.5');
 assert.equal(config.intent.stepwise.staged_entry,undefined);
 assert.deepEqual(config.legs.map(l=>l.symbol),['BTCUSDT','BTC-USD']);
 for(const field of ['history_entry_pct','history_exit_pct']){
  for(const value of ['','not numeric','-100','100'])assert.throws(()=>buildSimpleConfig({...common,[field]:value},identities,quote));
 }
});
test('funding warnings explain observed numbers; unresolved funding is never a zero dollar gain',()=>{
 const {fundingReasons}=require('../funding_collector/live_ui/app.js');
 const m={warnings:['income_drop_30pct','negative_current','negative_hour','loss_8h'].map(code=>({code})),
  start_usd_hr:'2',current_usd_hr:'-1',average_1h_usd_hr:'-.5',loss_8h_usd:'8',loss_threshold_usd:'6'};
 const lines=fundingReasons(m);
 assert.match(lines[0],/30%.*2,00.*-1,00/);
 assert.match(lines[1],/-1,00/);
 assert.match(lines[2],/-0,50/);
 assert.match(lines[3],/8,00.*6,00/);
 assert.deepEqual(fundingReasons({warnings:[]}),[]);
});
test('Extended never rounds the chosen SDK cap up, including legacy scientific notation',()=>{
 for(const [saved,expected] of [
  ['0.00050000000000000000001','0.0005'],['4.9999999999999999999e-4','4.9999999999999999999e-4'],['0','0']
 ]){
  assert.equal(buildSimpleConfig(common,identities,quote,[null,saved]).legs[1].fee_rate_cap,expected);
 }
});

test('creation sends one configure then one checked launch of its exact strategy',async()=>{
 const calls=[],config=buildSimpleConfig(common,identities,quote);
 const row={strategies:[{id:'draft',intent:config.intent}]};
 const client={async mutate(name,body){calls.push([name,body]);return row;}};
 const start=createAndLaunch(client);
 let valid=true;
 const options={confirmed:true,current:()=>valid};
 const first=start(config,options);await start(config,options);await first;
 assert.deepEqual(calls,[['configure',{config}],['launch',{strategy_id:'draft',positions_flat_confirmed:true}]]);
 calls.length=0;
 await assert.rejects(start(config,{...options,confirmed:false}));
 assert.deepEqual(calls,[]);
 const interrupted=start(config,options);valid=false;await assert.rejects(interrupted,/STALE/);
 assert.equal(calls.length,1);
});
test('creation refusal and changed server strategy prevent launch',async()=>{
 const config=buildSimpleConfig(common,identities,quote);
 for(const changed of [true,false]){
  let count=0;
  const start=createAndLaunch({async mutate(){count++;if(!changed)throw Error('refused');return {strategies:[]};}});
  await assert.rejects(start(config,{confirmed:true,current:()=>true}));assert.equal(count,1);
 }
});
test('a fresh quote cannot substitute a relisted market for the selected asset ID',()=>{
 const chosen=[{symbol:'BTCUSDT',asset_id:'9007199254740993'},{symbol:'ETH-USD',asset_id:8}];
 const fresh={legs:[{symbol:'BTC',public_symbol:'BTCUSDT',asset_id:'9007199254740993'},
  {symbol:'ETH',public_symbol:'ETH-USD',asset_id:8}]};
 assert.deepEqual(buildSimpleConfig(common,identities,fresh,[],chosen).legs.map(x=>x.symbol),['BTC','ETH']);
 chosen[0].asset_id='9007199254740992';
 assert.throws(()=>buildSimpleConfig(common,identities,fresh,[],chosen),/INVALID_PAIR/);
 chosen[0].asset_id=fresh.legs[0].asset_id;chosen[1].symbol='OTHER-USD';
 assert.throws(()=>buildSimpleConfig(common,identities,fresh,[],chosen),/INVALID_PAIR/);
});
test('worker book sources distinguish REST fallback from a stale WS sample per physical leg',()=>{
 const {bookSourceText}=require('../funding_collector/live_ui/app.js');
 const books={primary:{source:'rest',observed_at:20,fresh_until:23},hedge:{source:'ws',observed_at:15,fresh_until:18}};
 assert.match(bookSourceText(books,21),/Первая: REST.*1 с.*Вторая: WS.*устар/i);
 assert.match(bookSourceText({primary:{source:'unavailable'},hedge:books.hedge},21),/Первая: нет свежих данных/);
});
