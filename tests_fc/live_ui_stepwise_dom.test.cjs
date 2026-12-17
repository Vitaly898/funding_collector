'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
test('new form has no mode selector or manual costs; exposes total and step directly',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
  assert.match(html,/name="notional_usd"/);
  assert.match(html,/name="order_notional_usd"/);
 for(const name of ['maker_fee_bps','taker_fee_bps','reserve_bps','min_entry_edge_bps','offset_pct','protection_bps'])assert.ok(!html.includes('name="'+name+'"'));
 assert.doesNotMatch(html,/stepwise.enabled|По умолчанию весь объём|Отступ цены/);
  assert.match(html,/Общий объём, \$/);assert.match(html,/Размер заявки, \$/);
 assert.doesNotMatch(html,/id="advanced-execution"/);
 const js=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 assert.doesNotMatch(js,/stepwise_enabled|stepwise-enabled|version:1/);
 assert.match(js,/stepwise-progress/);
 // The public projection contains intent.stepwise, not private mode/children.
 const {stepwiseSummary}=require('../funding_collector/live_ui/app.js');
 assert.equal(typeof stepwiseSummary,'function');
 const summary=stepwiseSummary({intent:{stepwise:{total_target:'.2',per_order_step:'.1'}},status:'COMPLETED_CONFIRMED',phase:'COMPLETE',primary_filled:'.2',hedge_filled:'.2'});
 assert.match(summary,/\.2/);assert.match(summary,/\.1/);assert.match(summary,/Исполнено/);
 assert.equal(stepwiseSummary({intent:{quantity:'.2'}}),null);
 assert.doesNotMatch(js,/s\.children/);
});
