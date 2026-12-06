'use strict';
const test=require('node:test');const assert=require('node:assert/strict');
const fs=require('node:fs');const ui=require('../funding_collector/live_ui/app.js');
function fixture(value='io:NVDA',disabled=false){
 const handlers={};const option={value,disabled};
 const select={value,size:3,disabled:false,selectedOptions:[option],addEventListener(type,fn){handlers[type]=fn;}};
 const query={value:'nVd'};let refresh=0;
 return {select,option,query,handlers,bind(){ui.bindPairChoices(select,()=>refresh++);},refresh:()=>refresh};
}
test('valid change collapses without changing literal identity/query and refreshes once',()=>{
 const f=fixture();f.bind();f.handlers.change({target:f.select});
 assert.equal(f.select.size,0);assert.equal(f.select.value,'io:NVDA');assert.equal(f.query.value,'nVd');assert.equal(f.refresh(),1);
 f.handlers.click({target:f.option});assert.equal(f.refresh(),1);
});
test('clicking the same selected option after another search collapses without reselection',()=>{
 const f=fixture();f.bind();f.handlers.click({target:f.option});
 assert.equal(f.select.size,0);assert.equal(f.select.value,'io:NVDA');assert.equal(f.refresh(),0);
 f.select.size=3;f.handlers.click({target:f.select});assert.equal(f.select.size,0);
});
test('placeholder, disabled option/control and no selected option never mutate selection',()=>{
 for(const kind of ['placeholder','option','control','empty']){
  const f=fixture(kind==='placeholder'?'':'io:NVDA',kind==='option');
  if(kind==='control')f.select.disabled=true;if(kind==='empty')f.select.selectedOptions=[];
  f.bind();f.handlers.click({target:f.option});assert.equal(f.select.size,3,kind);
  assert.equal(f.select.value,kind==='placeholder'?'':'io:NVDA');assert.equal(f.refresh(),0);
  f.handlers.change({target:f.select});assert.equal(f.select.size,3,kind);
  // Retain the pre-existing change invalidation fence even for an invalid value.
  assert.equal(f.refresh(),1,kind);
 }
});
test('keyboard-style change is independent of the other leg and click never refreshes twice',()=>{
 const first=fixture('io:NVDA'),other=fixture('DOGE');first.bind();other.bind();
 first.handlers.change({target:first.select});first.handlers.click({target:first.select});
 assert.equal(first.select.size,0);assert.equal(first.refresh(),1);
 assert.equal(other.select.size,3);assert.equal(other.select.value,'DOGE');assert.equal(other.refresh(),0);
 other.handlers.click({target:other.option});assert.equal(other.select.size,0);assert.equal(other.refresh(),0);
});
test('click on placeholder or disabled row does not confirm a retained valid selection',()=>{
 for(const target of [{value:'',disabled:false},{value:'UNSUPPORTED',disabled:true}]){
  const f=fixture();f.bind();f.handlers.click({target});
  assert.equal(f.select.size,3);assert.equal(f.select.value,'io:NVDA');assert.equal(f.refresh(),0);
 }
});
test('production pair loop binds actual events through tested seam',()=>{
 const source=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 assert.match(source,/bindPairChoices\(\$\('pair-select-'\+n\),\(\)=>\{invalidate\(\);syncPrice\(n\);\}\)/);
});
