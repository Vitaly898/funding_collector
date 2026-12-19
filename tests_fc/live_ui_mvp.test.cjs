'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {bindMarketPicker,createMarketLoader}=require('../funding_collector/live_ui/app.js');

class Element extends EventTarget {
 constructor(){
  super();
  this.attributes={};this.dataset={};this.children=[];this.value='';
  this.classList={add(){},remove(){}};
  this.ownerDocument={createElement:()=>new Element()};
 }
 setAttribute(name,value){this.attributes[name]=value;}
 removeAttribute(name){delete this.attributes[name];}
 replaceChildren(...children){this.children=children;}
 select(){}
 focus(){}
 scrollIntoView(){}
}
function picker(rows){
 const nodes=Object.fromEntries(['input','button','list','status','selection'].map(key=>[key,new Element()]));
 nodes.list.id='results';
 let changes=0;
 const api=bindMarketPicker({...nodes,onChange:()=>changes++});
 api.setCatalog(rows);
 const fire=(type,props={})=>nodes.input.dispatchEvent(Object.assign(new Event(type,{cancelable:true}),props));
 return {...api,...nodes,changes:()=>changes,key:key=>fire('keydown',{key}),type(value){nodes.input.value=value;fire('input');}};
}
const nvda={symbol:'io:NVDA',label:'Nvidia',supported:true,asset_id:71};
const retired={symbol:'NVDA:old',label:'Nvidia',supported:false,reason:'Снят с торгов'};
test('keyboard selection requires confirmation and preserves the exact venue symbol',()=>{
 const first=picker([retired,nvda]),other=picker([{symbol:'kPEPE',supported:true}]);
 other.key('ArrowDown');other.key('Enter');
 first.type('NvId');
 assert.equal(first.selection.value,'');
 assert.equal(first.list.children.length,2);
 assert.equal(first.list.children[0].attributes['aria-disabled'],'true');
 assert.equal(first.key('Enter'),false,'Enter never submits the form');
 assert.equal(first.selection.value,'');
 first.key('ArrowDown');
 assert.equal(first.input.attributes['aria-activedescendant'],'results-1');
 first.key('Enter');
 assert.equal(first.input.value,'io:NVDA');assert.equal(first.selection.value,'io:NVDA');
 assert.equal(first.input.attributes['aria-expanded'],'false');assert.equal(first.list.hidden,true);
 assert.equal(other.selection.value,'kPEPE');
 assert.equal(first.changes(),1);
 first.type('no such market');
 assert.equal(first.selection.value,'');assert.equal(first.changes(),2);
 assert.match(first.status.textContent,/Ничего не найдено/);
 first.key('Escape');
 assert.equal(first.input.value,'');assert.equal(first.list.hidden,true);
 assert.equal(other.input.value,'kPEPE');
});
test('click, blur and catalog replacement cannot silently select another contract',()=>{
 const f=picker([retired,nvda]);
 f.button.dispatchEvent(new Event('click'));
 assert.equal(f.input.attributes['aria-expanded'],'true');
 const click=i=>{
  const e=new Event('click');
  Object.defineProperty(e,'target',{value:{closest:()=>f.list.children[i]}});
  f.list.dispatchEvent(e);
 };
 click(0);assert.equal(f.selection.value,'');
 click(1);assert.equal(f.selection.value,'io:NVDA');assert.equal(f.changes(),1);
 f.button.dispatchEvent(new Event('click'));click(1);assert.equal(f.changes(),1);
 f.input.dispatchEvent(new Event('click'));f.input.dispatchEvent(new Event('blur'));
 assert.equal(f.input.value,'io:NVDA');assert.equal(f.list.hidden,true);
 f.setCatalog([{symbol:'NVDA',supported:true}],'io:NVDA');
 assert.equal(f.input.value,'');assert.equal(f.selection.value,'');
 f.setCatalog([]);
 assert.equal(f.input.disabled,true);assert.equal(f.button.disabled,true);
});
test('form contains one combobox per leg and one consent-bound launch footer',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 const modal=html.split('<dialog id="strategy-modal"')[1].split('</dialog>')[0];
 assert.equal((modal.match(/role="combobox"/g)||[]).length,2);
 for(const n of [0,1]){
  assert.match(modal,new RegExp(`for="market-search-${n}">Инструмент`));
  assert.match(modal,new RegExp(`aria-controls="market-list-${n}"`));
  assert.match(modal,new RegExp(`id="market-list-${n}"[^>]+role="listbox"[^>]+hidden`));
  assert.match(modal,new RegExp(`id="pair-select-${n}" type="hidden"`));
 }
 const footer=modal.split('<div class="strategy-footer">')[1];
 assert.match(footer,/id="create-flat-confirmed" type="checkbox" required/);
 assert.match(footer,/id="save-config" type="submit"[^>]*>Создать и запустить/);
 assert.equal((modal.match(/type="submit"/g)||[]).length,1);
 assert.doesNotMatch(modal,/entry_threshold_mode|entry_pricing|volume-farming|extended_fee_/);
});
test('removing a connection invalidates its outstanding market request without reloading the other leg',async()=>{
 let complete;
 const requests=[],events=[];
 const loader=createMarketLoader({
  client:{markets(deployment){requests.push(deployment);return new Promise(resolve=>{complete=resolve;});}},
  onChange:(leg,state)=>events.push([leg,state])
 });
 const pending=loader.load(0,'removed');
 await loader.load(0,'');
 complete({markets:[nvda]});
 await pending;
 assert.deepEqual(requests,['removed']);
 assert.deepEqual(events,[[0,{status:'loading',rows:[]}],[0,{status:'idle',rows:[]}]]);
});
