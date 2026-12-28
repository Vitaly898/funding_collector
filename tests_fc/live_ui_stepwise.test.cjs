'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');
const {buildSimpleConfig,buildFarmingPolicy,statusText,shiftDecimal,closedDollarResult,entryPreviewEconomics}=require('../funding_collector/live_ui/app.js');
test('entry preview compares a historical threshold but prices both scenarios at executable quotes',()=>{
 const snapshot={quantity:'10',long:{mid:'100',entry:'101',close:'99'},short:{mid:'104',entry:'103',close:'105'}};
 const result=entryPreviewEconomics(snapshot,{history_entry_pct:'4',history_exit_pct:'0',preview_funding_usd:'3'});
 assert.equal(result.meetsThreshold,true);
 assert.equal(result.entry,20);
 assert.equal(result.current,-40);
 assert.ok(Math.abs(result.scenario-(20+990-105000/104))<1e-10);
 assert.equal(result.scenarioWithFunding,result.scenario+3);
 const incomplete=entryPreviewEconomics(snapshot,{history_entry_pct:'4,1',history_exit_pct:'0'});
 assert.equal(incomplete.meetsThreshold,false);
 assert.equal(incomplete.scenarioWithFunding,null);
});
test('moving the graph entry reprices only the convergence scenario',()=>{
 const snapshot={quantity:'10',long:{mid:'100',entry:'101',close:'99'},short:{mid:'104',entry:'103',close:'105'}};
 const options={history_exit_pct:0,preview_funding_usd:'3'};
 const base=entryPreviewEconomics(snapshot,options,4);
 const shifted=entryPreviewEconomics(snapshot,options,6);
 assert.ok(Math.abs(base.scenario-entryPreviewEconomics(snapshot,options).scenario)<1e-10);
 assert.ok(Math.abs(shifted.scenario-base.scenario-2*103/104*10)<1e-10);
 assert.equal(shifted.scenarioWithFunding,shifted.scenario+3);
 assert.equal(shifted.current,base.current);
 assert.equal(shifted.executableSpread,base.executableSpread);
});
test('closed result adds settled funding to combined signed trade PnL and subtracts fees',()=>{
 const leg=price=>({average_price:String(price),quantity:'1',fees_by_currency:{USDC:'0.25'}});
 const state={intent:{side:'buy'},analytics:{primary:leg(100),hedge:leg(103)},
  exit:{analytics:{primary:leg(102),hedge:leg(104)}}};
 assert.deepEqual(closedDollarResult(state,'0.5'),{gross:1,funding:0.5,fees:1,total:0.5});
 assert.deepEqual(closedDollarResult(state,'0'),{gross:1,funding:0,fees:1,total:0});
 assert.deepEqual(closedDollarResult(state,null),{gross:1,funding:null,fees:1,total:null});
 state.exit.analytics.hedge.fees_by_currency=null;
 assert.deepEqual(closedDollarResult(state,'0.5'),{gross:1,funding:0.5,fees:null,total:null});
});
test('percent fields convert exactly to and from the saved basis-point units',()=>{
 assert.equal(shiftDecimal('0,0688',2),'6.88');
 assert.equal(shiftDecimal('0.0031303',2),'0.31303');
 assert.equal(shiftDecimal('-0,05',2),'-5');
 assert.equal(shiftDecimal('6.88',-2),'0.0688');
 assert.equal(shiftDecimal('-0.31303',-2),'-0.0031303');
 assert.equal(shiftDecimal('0',2),'0');
 assert.equal(shiftDecimal('',2),null);
});
test('unhedged quantity and action stay visible for a refused hedge',()=>{
 const {hedgeNotice}=require('../funding_collector/live_ui/app.js');
 const state={intent:{stepwise:{}},status:'ATTENTION',residual_base:'-0.000000000000000001',
  journal:[{event:'partial_hedge_below_minimum'}]};
 assert.match(hedgeNotice(state,false),/Остаток хеджа: 0\.000000000000000001.*минимум.*остановлен/);
 assert.match(hedgeNotice({...state,journal:[{event:'hedge_residual_below_minimum'}]},false),/минимум/);
 assert.match(hedgeNotice({...state,status:'RUNNING',journal:[{event:'hedge_reconciliation_pending'}]},true),/прежн.*IOC.*не отправ/);
 assert.match(hedgeNotice({...state,status:'RUNNING',journal:[{event:'hedge_book_retry'}]},true),/незахеджированный объём.*перепроверит позиции/);
 assert.equal(hedgeNotice({...state,residual_base:'0.00'},false),null);
});
test('exit progress distinguishes expiry from confirmed closure and keeps exact physical balances',()=>{
 const {targetExitProgress}=require('../funding_collector/live_ui/app.js');
 const exit={exit_target_bps:'-5',exit_deadline:4600,status:'WAITING',phase:'BASELINE',
  remaining_primary:'0.03',remaining_hedge:'0.030000000000000001'};
 assert.match(targetExitProgress(exit,true,4510),/−?[-0-9,]+%.*1 мин 30 с/);
 assert.match(targetExitProgress({...exit,exit_target_bps:'0.000001'},true,4510),/S ≤ 0,00000001%/);
 assert.match(targetExitProgress({...exit,status:'RUNNING',phase:'PRIMARY_PENDING'},true,4601),/Срок истёк.*свер/i);
 const failed=targetExitProgress({...exit,status:'ATTENTION',failure:{code:'position_refused'}},false,4610);
 assert.match(failed,/0\.03 \/ 0\.030000000000000001/);assert.match(failed,/остановлен.*position_refused/i);
 const dust={...exit,status:'ATTENTION',residual_base:'-0.005',journal:[{event:'partial_hedge_below_minimum'}]};
 assert.match(targetExitProgress(dust,false,4610),/минимум.*0\.005/);
 assert.match(targetExitProgress({...exit,status:'ATTENTION',journal:[{event:'exit_maker_cancel_requires_attention'}]},false,4610),/отмен.*лимитк/i);
 const unknown={...exit,status:'RUNNING',journal:[{event:'primary_reconciliation_pending'}]};
 assert.match(targetExitProgress(unknown,true,4610),/прежн.*IOC.*не отправ/i);
 assert.equal(targetExitProgress({status:'WAITING'},true,5000),null);
});
test('new strategy always serializes v2 without a mode flag, exact quantity and server-owned costs',()=>{
 const common={id:'ui-v2',quantity:'0.2',side:'buy',per_order_step:'0.1',maker_fee_bps:'0',taker_fee_bps:'4',reserve_bps:'3',min_entry_edge_bps:'5',max_notional:'1000',max_slippage_bps:'100',lifetime:'60',poll_seconds:'0.1'};
 const identities=[{deployment:'hyperliquid-mainnet-native'},{deployment:'lighter-core-mainnet'}];
 const quote={observed_at:Date.now()/1000,max_age_seconds:3,legs:[{symbol:'XRP',asset_id:1},{symbol:'DOGE',asset_id:77}]};
 const c=buildSimpleConfig(common,identities,quote);
 assert.equal(c.version,2);assert.equal(c.intent.stepwise.mode,'DN_PRIVATE_INDEPENDENT_V1');assert.equal(c.intent.stepwise.per_order_step,'0.1');assert.equal(c.intent.stepwise.total_target,'0.2');assert.equal(c.intent.stepwise.maker_timeout_seconds,60);assert.deepEqual(Object.keys(c.intent.stepwise).sort(),['maker_timeout_seconds','mode','per_order_step','total_target']);assert.ok(!('primary_price' in c.intent));
 for(const quantity of ['', '0','-1','Infinity','1e3'])assert.throws(()=>buildSimpleConfig({...common,quantity},identities,quote),/INVALID_STEPWISE/);
 assert.equal(buildSimpleConfig({...common,leverage:'10'},identities,quote).intent.stepwise.leverage,10);
  assert.equal(buildSimpleConfig({...common,entry_pricing:'hedge',buffer_bps:'5'},identities,quote).intent.stepwise.pricing_rule,'HEDGE_BOUND_V1');
  for(const entry_pricing of ['hedge','near_taker']){
   for(const pct of ['0','0,005']){
     const buffer_bps=shiftDecimal(pct,2);
     const fixed=buildSimpleConfig({...common,entry_pricing,buffer_bps},identities,quote).intent.stepwise;
     assert.equal(fixed.buffer_bps,buffer_bps);
     assert.ok(!('wait_for_mid_spread' in fixed));
   }
   const staged=buildSimpleConfig({...common,entry_pricing,entry_threshold_mode:'staged'},identities,quote).intent.stepwise;
   assert.equal(staged.staged_entry,true);
    assert.equal(staged.buffer_bps,'0');
  }
  assert.equal(buildSimpleConfig({...common,entry_pricing:'offset',entry_threshold_mode:'staged'},identities,quote).intent.stepwise.staged_entry,undefined);
 assert.throws(()=>buildSimpleConfig({...common,leverage:'0'},identities,quote),/INVALID_STEPWISE/);
 assert.equal(buildSimpleConfig({...common,quantity:'0.25'},identities,quote).intent.stepwise.total_target,'0.25');
 assert.equal(buildSimpleConfig({...common,quantity:'10',per_order_step:'.1'},identities,quote).version,2);
 assert.equal(buildSimpleConfig({...common,quantity:'10.1',per_order_step:'.1'},identities,quote).version,2);
 assert.equal(buildSimpleConfig({...common,per_order_step:'0.0003'},identities,quote).version,2);
 assert.equal(buildSimpleConfig(common,identities,{...quote,observed_at:0}).version,2);
 assert.throws(()=>buildFarmingPolicy({...common,farming_enabled:'on'},identities.map(i=>i.deployment)));
 assert.match(statusText('WAITING'),/Ожидает/);
});

test('unverified server fees are explained without pretending configuration authorizes execution',()=>{
 const {entryCostText}=require('../funding_collector/live_ui/app.js');
 assert.match(entryCostText({entry_cost_policy:{state:'UNRESOLVED',reason:'fees_unavailable'}}),/Комиссии не подтверждены.*Проверить аккаунты.*заблокирован/);
 assert.equal(entryCostText({}), ''); // Persisted legacy configs have no automatic-fee projection.
 assert.match(entryCostText({entry_cost_policy:{version:'DN_PRIVATE_INDEPENDENT_V1',state:'UNAVAILABLE'}}),/не запрашиваются/);
 assert.match(entryCostText({checked:true,entry_cost_policy:{state:'VERIFIED'}}),/Комиссии подтверждены сервером/);
 assert.doesNotMatch(entryCostText({checked:true,entry_cost_policy:{state:'VERIFIED'}}),/запуск заблокирован/);
 assert.match(entryCostText({checked:false,entry_cost_policy:{state:'VERIFIED'}}),/сохранены.*повторная проверка/);
 assert.match(entryCostText({checked:true,entry_cost_policy:{state:'VERIFIED'}}),/отдельного разрешения/);
 assert.doesNotMatch(entryCostText({entry_cost_policy:{state:'SOMETHING_NEW'}}),/подтверждены сервером/);
});
