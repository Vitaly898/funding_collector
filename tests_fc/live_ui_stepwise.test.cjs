'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');
const {buildSimpleConfig,buildFarmingPolicy,statusText}=require('../funding_collector/live_ui/app.js');
test('explicit stepwise UI serializes total, step and all cost assumptions without frozen prices',()=>{
 const common={id:'ui-v2',quantity:'0.2',side:'buy',per_order_step:'0.1',stepwise_enabled:'on',maker_fee_bps:'0',taker_fee_bps:'4',reserve_bps:'3',min_entry_edge_bps:'5',max_notional:'1000',max_slippage_bps:'100',lifetime:'60',poll_seconds:'0.1'};
 const identities=[{deployment:'hyperliquid-mainnet-native'},{deployment:'lighter-core-mainnet'}];
 const quote={observed_at:Date.now()/1000,max_age_seconds:3,legs:[{symbol:'XRP',asset_id:1},{symbol:'DOGE',asset_id:77}]};
 const c=buildSimpleConfig(common,identities,quote);
 assert.equal(c.version,2);assert.equal(c.intent.stepwise.per_order_step,'0.1');assert.equal(c.intent.stepwise.total_target,'0.2');assert.equal(c.intent.stepwise.maker_fee_bps,'0');assert.ok(!('primary_price' in c.intent));
 assert.throws(()=>buildSimpleConfig({...common,maker_fee_bps:''},identities,quote));
 assert.throws(()=>buildSimpleConfig({...common,per_order_step:'0.0003'},identities,quote));
 assert.throws(()=>buildFarmingPolicy({...common,farming_enabled:'on'},identities.map(i=>i.deployment)));
 assert.match(statusText('WAITING'),/Ожидает/);
});
