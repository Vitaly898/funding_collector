'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
test('real strategy form exposes explicit v2 opt-in and required owner cost inputs',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 for(const name of ['stepwise_enabled','per_order_step','maker_fee_bps','taker_fee_bps','reserve_bps','min_entry_edge_bps'])assert.match(html,new RegExp('name="'+name+'"'));
 assert.match(html,/id="stepwise-fields" disabled/);
 const js=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 assert.match(js,/stepwise-enabled.*addEventListener/);
 assert.match(js,/stepwise-progress/);
 // The public projection contains intent.stepwise, not private mode/children.
 const {stepwiseSummary}=require('../funding_collector/live_ui/app.js');
 assert.equal(typeof stepwiseSummary,'function');
 const summary=stepwiseSummary({intent:{stepwise:{total_target:'.2',per_order_step:'.1'}},status:'COMPLETED_CONFIRMED',phase:'COMPLETE',primary_filled:'.2',hedge_filled:'.2'});
 assert.match(summary,/\.2/);assert.match(summary,/\.1/);assert.match(summary,/Исполнено/);
 assert.equal(stepwiseSummary({intent:{quantity:'.2'}}),null);
 assert.doesNotMatch(js,/s\.children/);
});
