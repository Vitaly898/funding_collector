'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {targetScenario,bindSpreadTarget}=require('../funding_collector/live_ui/app.js');

test('four days at the observed signed hourly rate; missing data is not zero',()=>{
 assert.deepEqual(targetScenario('1000','0.20','0','2.5'),{price:2,funding:24,total:26});
 assert.deepEqual(targetScenario('500','0','0.2','-2.5'),{price:-1,funding:-12,total:-13});
 assert.deepEqual(targetScenario('500','0','0.2',null),{price:-1,funding:null,total:null});
 assert.deepEqual(targetScenario('500','0','0.2','0'),{price:-1,funding:0,total:-1});
 assert.equal(targetScenario('1000','0','0','1E-7').funding,0.00000096);
 for(const bad of ['',null,'100','-100','101']){
  assert.equal(targetScenario('500',bad,'0','2').price,null);
  assert.equal(targetScenario('500','0',bad,'2').total,null);
 }
});

test('target handles update the named form input and emit its input event',()=>{
 for(const name of ['history_entry_pct','history_exit_pct']){
  const field=new EventTarget(),slider=new EventTarget();
  field.name=name;field.value='0.2';
  const updates=[];
  field.addEventListener('input',()=>updates.push([field.name,field.value]));
  bindSpreadTarget(slider,field,()=>({min:0,max:1}),event=>event.clientY,()=>{});
  slider.dispatchEvent(Object.assign(new Event('keydown'),{key:'ArrowUp'}));
  assert.deepEqual(updates,[[name,'0.22']]);
 }
});

test('both form targets have explicit defaults outside the history visibility gate',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 for(const [name,value] of [['history_entry_pct','0.20'],['history_exit_pct','0']]){
  assert.equal(html.split(`name="${name}"`).length,2);
  const field=html.match(new RegExp(`<input[^>]*name="${name}"[^>]*>`))[0];
  assert.match(field,/type="number"/);
  assert.ok(field.includes(`value="${value}"`));
  assert.ok(html.indexOf(field)<html.indexOf('id="pair-spread"'));
 }
 for(const days of [1,7,28])assert.ok(html.includes(`data-history-days="${days}"`));
});
