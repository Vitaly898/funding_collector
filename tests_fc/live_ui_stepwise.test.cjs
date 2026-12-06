'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');
const {buildSimpleConfig,buildFarmingPolicy,statusText}=require('../funding_collector/live_ui/app.js');
test('new strategy always serializes v2 without a mode flag, exact quantity and server-owned costs',()=>{
 const common={id:'ui-v2',quantity:'0.2',side:'buy',per_order_step:'0.1',maker_fee_bps:'0',taker_fee_bps:'4',reserve_bps:'3',min_entry_edge_bps:'5',max_notional:'1000',max_slippage_bps:'100',lifetime:'60',poll_seconds:'0.1'};
 const identities=[{deployment:'hyperliquid-mainnet-native'},{deployment:'lighter-core-mainnet'}];
 const quote={observed_at:Date.now()/1000,max_age_seconds:3,legs:[{symbol:'XRP',asset_id:1},{symbol:'DOGE',asset_id:77}]};
 const c=buildSimpleConfig(common,identities,quote);
 assert.equal(c.version,2);assert.equal(c.intent.stepwise.mode,'DN_PRIVATE_INDEPENDENT_V1');assert.equal(c.intent.stepwise.per_order_step,'0.1');assert.equal(c.intent.stepwise.total_target,'0.2');assert.deepEqual(Object.keys(c.intent.stepwise).sort(),['mode','per_order_step','total_target']);assert.ok(!('primary_price' in c.intent));
 for(const quantity of ['', '0','-1','Infinity','1e3'])assert.throws(()=>buildSimpleConfig({...common,quantity},identities,quote),/INVALID_STEPWISE/);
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
