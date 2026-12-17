'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
const UI=require('../funding_collector/live_ui/app.js');
test('stopped process does not present saved RUNNING as active execution',()=>{
 assert.match(UI.statusText('RUNNING',{running:false}),/Остановлена/);
 assert.match(UI.statusText('WAITING',{running:false}),/Остановлена/);
 assert.equal(UI.statusText('COMPLETED_CONFIRMED',{running:false}),'Исполнено');
 assert.equal(UI.statusText('RUNNING',{running:true}),'Исполняется');
});
const response=(data,status=200)=>({ok:status<400,status,json:async()=>data});
test('client permits exact CSRF new API payloads and exposes only safe conflict enums',async()=>{
 const calls=[];const client=UI.createClient({fetch:async(path,options)=>{calls.push({path,options});return path==='/api/auth/status'?response({authenticated:true,csrf_token:'synthetic-csrf'}):response({error:'runtime_locked'},409);}});
 await client.bootstrap();
 for(const [name,body] of [['unlock-runtime',{passphrases:['synthetic-first-pass','synthetic-second-pass']}],['launch',{strategy_id:'a',positions_flat_confirmed:true}],['launch-exit',{strategy_id:'a',min_spread_bps:'0',confirmed:true}],['delete-strategy',{strategy_id:'a',confirmed:true}]]){
  await assert.rejects(client.mutate(name,body),{message:'runtime_locked'});
  const req=calls.at(-1);assert.equal(req.path,'/api/live/'+name);assert.deepEqual(JSON.parse(req.options.body),body);assert.equal(req.options.headers['X-CSRF-Token'],'synthetic-csrf');
 }
});
function fixture(){
 const node=()=>Object.assign(new EventTarget(),{disabled:false,textContent:'',hidden:false});
 const dialog=Object.assign(node(),{open:false,showModal(){this.open=true;},close(){this.open=false;this.dispatchEvent(new Event('close'));}});
 const checkbox=Object.assign(node(),{checked:false,required:true});const submit=node(),message=node(),link=node(),cancel=node();
 const calls=[];let resolve;const client={authenticated:true,generation:1,mutate:(name,body)=>{calls.push({name,body});return new Promise(r=>resolve=r);}};
 const renders=[];let row={strategies:[{id:'a'},{id:'b'}],vaults:[{automatic_ready:true},{automatic_ready:true}],runtime_unlock:{ready:false,expires_at:0},running:false};
 const flow=UI.createLaunchFlow({client,dialog,checkbox,submit,message,link,cancel,onResult:r=>renders.push(r)});
 flow.update(row);return {flow,dialog,checkbox,submit,message,link,cancel,calls,client,renders,resolve:r=>resolve(r),row};
}
test('opening is read-only, unchecked required consent blocks submit, duplicate submit is fenced',async()=>{
 const f=fixture();f.flow.open('a');assert.equal(f.dialog.open,true);assert.equal(f.checkbox.checked,false);assert.equal(f.submit.disabled,true);assert.equal(f.calls.length,0);
 await f.flow.submit();assert.equal(f.calls.length,0);
 f.checkbox.checked=true;f.checkbox.dispatchEvent(new Event('change'));assert.equal(f.submit.disabled,false);
 const pending=f.flow.submit();f.flow.submit();assert.equal(f.calls.length,1);assert.deepEqual(f.calls[0],{name:'launch',body:{strategy_id:'a',positions_flat_confirmed:true}});assert.equal(f.submit.disabled,true);
 f.resolve({strategies:[]});await pending;assert.equal(f.dialog.open,false);assert.equal(f.checkbox.checked,false);assert.equal(f.renders.length,1);
});
test('a running strategy does not block the launch dialog for another strategy',async()=>{
 const f=fixture();
 const row={...f.row,running:true,strategy_runs:{
  a:{running:true,vaults:[]},
  b:{running:false,vaults:f.row.vaults}
 }};
 f.flow.update(row);
 f.flow.open('a');
 assert.equal(f.dialog.open,false);
 f.flow.open('b');
 assert.equal(f.dialog.open,true);
 f.checkbox.checked=true;
 const pending=f.flow.submit();
 assert.deepEqual(f.calls,[{name:'launch',body:{strategy_id:'b',positions_flat_confirmed:true}}]);
 f.resolve(row);
 await pending;
 assert.equal(f.dialog.open,false);
});
test('locked modal opens with correction path; cancel and late target/session responses never repaint',async()=>{
 const f=fixture();f.row.vaults[0].automatic_ready=false;f.flow.update(f.row);f.flow.open('a');assert.equal(f.dialog.open,true);assert.equal(f.link.hidden,false);assert.match(f.message.textContent,/готовность ключей в Подключениях/);
 f.checkbox.checked=true;await f.flow.submit();assert.equal(f.calls.length,0);
 f.row.vaults[0].automatic_ready=true;f.flow.update(f.row);f.cancel.dispatchEvent(new Event('click'));assert.equal(f.dialog.open,false);assert.equal(f.checkbox.checked,false);
 f.flow.open('a');f.checkbox.checked=true;const pending=f.flow.submit();f.flow.update({...f.row,strategies:[{id:'b'}]});f.flow.open('b');f.resolve({strategies:[{id:'a'}]});await pending;assert.equal(f.renders.length,0);assert.equal(f.checkbox.checked,false);
 f.checkbox.checked=true;const second=f.flow.submit();f.client.generation++;f.flow.reset();f.resolve({strategies:[{id:'b'}]});await second;assert.equal(f.renders.length,0);assert.equal(f.dialog.open,false);
});
test('queued close from previous opening cannot dismiss a reopened target',()=>{
 const f=fixture();f.flow.open('a');f.flow.reset();f.flow.open('b');f.dialog.dispatchEvent(new Event('close'));assert.equal(f.dialog.open,true);f.checkbox.checked=true;f.checkbox.dispatchEvent(new Event('change'));assert.equal(f.submit.disabled,false);
});
test('delete shares target/session fence, unknown credentials block launch, running blocks deletion',async()=>{
 const f=fixture();f.row.vaults=[];f.flow.update(f.row);f.flow.open('a');f.checkbox.checked=true;await f.flow.submit();assert.equal(f.calls.length,0);
 const d=fixture();const flow=UI.createLaunchFlow({client:d.client,dialog:d.dialog,submit:d.submit,message:d.message,cancel:d.cancel,action:'delete-strategy',onResult:r=>d.renders.push(r)});
 flow.update(d.row);flow.open('a');const pending=flow.submit();assert.deepEqual(d.calls[0],{name:'delete-strategy',body:{strategy_id:'a',confirmed:true}});d.resolve({strategies:[]});await pending;assert.equal(d.renders.length,1);
 flow.update({...d.row,running:true});flow.open('b');assert.equal(d.dialog.open,false);
});
test('runtime binds new dialogs and unlock while deleting old page handlers',()=>{
 const code=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 assert.doesNotMatch(code,/strategy-detail|back-strategies|Лайв · открыть детали|\['check','start'\]/);
 for(const id of ['launch-form','exit-form','delete-form','runtime-unlock'])assert.ok(code.includes("$('"+id+"').addEventListener('submit'"),id);
 assert.match(code,/action:'delete-strategy'/);assert.match(code,/client\.mutate\('unlock-runtime'/);
});
test('exit opens without submitting, confirms one selected policy and preserves a resumed exit',async()=>{
 const f=fixture(),exitMode={value:'wait'};
 const flow=UI.createLaunchFlow({client:f.client,dialog:f.dialog,submit:f.submit,message:f.message,cancel:f.cancel,action:'launch-exit',exitMode,onResult:r=>f.renders.push(r)});
 const state={status:'COMPLETED_CONFIRMED',intent:{id:'a',stepwise:{mode:'DN_PRIVATE_INDEPENDENT_V1'}}};
 flow.update({...f.row,state});
 flow.open('b');assert.equal(f.dialog.open,false);
 flow.open('a');assert.equal(f.dialog.open,true);assert.equal(f.calls.length,0);
 f.cancel.dispatchEvent(new Event('click'));assert.equal(f.calls.length,0);
 for(const [mode,exit,expected] of [
  ['wait',null,{min_spread_bps:'0',round_trip:true,staged_exit:false}],
  ['fast',null,{min_spread_bps:'-5',round_trip:true,staged_exit:true}],
  ['wait',{status:'WAITING',min_spread_bps:'0',entry_basis:{},staged_exit:true},{min_spread_bps:'0',round_trip:true,staged_exit:true}]
 ]){
  flow.update({...f.row,state:{...state,exit}});
  flow.open('a');exitMode.value=mode;
  const count=f.calls.length,pending=flow.submit();await flow.submit();
  assert.equal(f.calls.length,count+1);
  assert.deepEqual(f.calls.at(-1),{name:'launch-exit',body:{strategy_id:'a',confirmed:true,...expected}});
  f.resolve({});await pending;
 }
 flow.update({...f.row,state:{...state,exit:{status:'COMPLETED_CONFIRMED'}}});
 flow.open('a');assert.equal(f.dialog.open,false);
});
test('actual markup replaces legacy page and forms with accessible compact native dialogs',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 assert.doesNotMatch(html,/strategy-detail|Лайв · открыть детали|ARM EXACT|id="check"|id="start"/);
 assert.match(html,/<dialog id="launch-modal" aria-labelledby="launch-title">/);assert.match(html,/id="launch-title">Подтверждаешь запуск\?/);
 assert.match(html,/<input id="positions-flat" name="positions_flat_confirmed" type="checkbox" required>/);assert.match(html,/Беру ответственность за существующие позиции и ордера/);
 const modal=html.split('<dialog id="launch-modal"')[1].split('</dialog>')[0];assert.doesNotMatch(modal,/password|passphrase|fee|ARM/);
 assert.match(html,/id="runtime-unlock"/);assert.match(html,/Обновить сохранённые подключения/);
});
