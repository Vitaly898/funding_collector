'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {portfolioPlot}=require('../funding_collector/live_ui/app.js');

test('a new portfolio uses the observed time span and does not magnify tiny moves',()=>{
 const data={at:10900,scope:'same',complete:true,total:'999.90',history:[[10000,'same','1000'],[10300,'same','999.95'],[10600,'same','999.92']]};
 for(const days of [1,7,30]){
  const plot=portfolioPlot(data,days);
  assert.equal(plot.start,10000);
  assert.equal(plot.full,false);
  assert.match(plot.path,/^M0\.00 /);
  assert.match(plot.path,/L900\.00 /);
  assert.ok(plot.high-plot.low>19);
 }
});
test('no fabricated line across missing samples, long gaps, or scope changes',()=>{
 const data={at:3400,scope:'b',complete:true,total:'2',history:[[100,'a','1'],[400,'a',null],[700,'a','1'],[2500,'a','1'],[3100,'b','2']]};
 const plot=portfolioPlot(data,1);
 assert.equal(plot.path.match(/M/g).length,4);
 assert.equal(plot.delta,null);
 assert.equal(portfolioPlot({...data,history:[[3400,'b','2']]},1),null);
});
