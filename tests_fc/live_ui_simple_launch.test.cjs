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
 for(const [name,body] of [['unlock-runtime',{passphrases:['synthetic-first-pass','synthetic-second-pass']}],['launch',{strategy_id:'a',positions_flat_confirmed:true}],['entry-decision',{strategy_id:'a',decision:'continue',attempt:2}],['launch-exit',{strategy_id:'a',min_spread_bps:'0',confirmed:true}],['delete-strategy',{strategy_id:'a',confirmed:true}]]){
  await assert.rejects(client.mutate(name,body),{message:'runtime_locked'});
  const req=calls.at(-1);assert.equal(req.path,'/api/live/'+name);assert.deepEqual(JSON.parse(req.options.body),body);assert.equal(req.options.headers['X-CSRF-Token'],'synthetic-csrf');
 }
});
test('a pause offers decisions for the observed attempt instead of normal launch',()=>{
 const f=fixture();
 const state={status:'ENTRY_PAUSED',entry_attempt:2,hedge_filled:'0.00',intent:{id:'a'}};
 f.flow.update({...f.row,state});f.flow.open('a');
 assert.equal(f.dialog.open,false);
 assert.match(UI.statusText(state.status,{running:false}),/пауз/i);
 assert.deepEqual(UI.entryDecisionLabels(state),{continue:'Продолжить ожидание ещё на час',finish:'Завершить попытку'});
 assert.deepEqual(UI.entryDecisionLabels({...state,hedge_filled:'.00000001'}),{continue:'Продолжить набор ещё на час',accept:'Оставить текущий объём'});
 assert.deepEqual(UI.entryDecisionLabels({...state,status:'RUNNING'}),{});
 f.flow.update({...f.row,state:{...state,status:'ENTRY_FINISHED'}});f.flow.open('a');
 assert.equal(f.dialog.open,false);
});
test('switching position monitoring requests funding for that exact strategy',async()=>{
 let requested;
 const client=UI.createClient({fetch:async path=>{requested=path;return response({id:'extra-2'});}});
 assert.deepEqual(await client.positionFunding('extra-2'),{id:'extra-2'});
 assert.equal(requested,'/api/live/position-funding?strategy_id=extra-2');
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
test('EVEDEX market close needs explicit submission and carries no spread target',async()=>{
 const f=fixture(),field=Object.assign(new EventTarget(),{value:'0.3'});
 const flow=UI.createLaunchFlow({client:f.client,dialog:f.dialog,submit:f.submit,message:f.message,cancel:f.cancel,
  exitTarget:field,action:'launch-exit',onResult:()=>{}});
 flow.update({...f.row,strategies:[{id:'a',legs:[{deployment:'lighter-core-mainnet'},{deployment:'evedex-arbitrum-one'}]}],
  state:{status:'COMPLETED_CONFIRMED',intent:{id:'a',stepwise:{mode:'DN_PRIVATE_INDEPENDENT_V1'}}}});
 flow.open('a');
 assert.equal(field.disabled,true);
 assert.equal(f.calls.length,0);
 const pending=flow.submit();
 assert.deepEqual(f.calls,[{name:'launch-exit',body:{strategy_id:'a',confirmed:true,exit_mode:'evedex_market'}}]);
 f.resolve(f.row);await pending;
});
test('runtime binds new dialogs and unlock while deleting old page handlers',()=>{
 const code=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 assert.doesNotMatch(code,/strategy-detail|back-strategies|Лайв · открыть детали|\['check','start'\]/);
 for(const id of ['launch-form','exit-form','delete-form','runtime-unlock'])assert.ok(code.includes("$('"+id+"').addEventListener('submit'"),id);
 assert.match(code,/action:'delete-strategy'/);assert.match(code,/client\.mutate\('unlock-runtime'/);
});
test('exit submits a signed chart spread in bps and resumes the exact previous grant',async()=>{
 const f=fixture(),exitTarget=Object.assign(new EventTarget(),{value:'0'});
 const flow=UI.createLaunchFlow({client:f.client,dialog:f.dialog,submit:f.submit,message:f.message,cancel:f.cancel,action:'launch-exit',exitTarget,onResult:r=>f.renders.push(r)});
 const state={status:'COMPLETED_CONFIRMED',intent:{id:'a',stepwise:{mode:'DN_PRIVATE_INDEPENDENT_V1'}}};
 flow.update({...f.row,state});
 flow.open('b');assert.equal(f.dialog.open,false);
 flow.open('a');assert.equal(f.dialog.open,true);assert.equal(f.calls.length,0);
 f.cancel.dispatchEvent(new Event('click'));assert.equal(f.calls.length,0);
 for(const [pct,exit,expected] of [
  ['0',null,{target_spread_bps:'0'}],
  ['-0,05',null,{target_spread_bps:'-5'}],
  ['+0.1291',null,{target_spread_bps:'12.91'}],
  ['99.999999999999999999',null,{target_spread_bps:'9999.9999999999999999'}],
  ['99',{status:'WAITING',exit_target_bps:'-10',min_spread_bps:'-10',exit_deadline:1000},{target_spread_bps:'-10'}],
  ['0',{status:'WAITING',min_spread_bps:'0',entry_basis:{},staged_exit:true},{min_spread_bps:'0',round_trip:true,staged_exit:true}]
 ]){
  flow.update({...f.row,state:{...state,exit}});
  flow.open('a');exitTarget.value=pct;
  const count=f.calls.length,pending=flow.submit();await flow.submit();
  assert.equal(f.calls.length,count+1);
  assert.deepEqual(f.calls.at(-1),{name:'launch-exit',body:{strategy_id:'a',confirmed:true,...expected}});
  f.resolve({});await pending;
 }
 flow.update({...f.row,state});flow.open('a');
 for(const bad of ['','not numeric','-100','1e-2']){
  exitTarget.value=bad;exitTarget.dispatchEvent(new Event('input'));
  const count=f.calls.length;await flow.submit();
  assert.equal(f.calls.length,count);assert.equal(f.submit.disabled,true);
 }
 // A command accepted by another tab must not turn this already-open form
 // into consent to resume a different target.
 flow.update({...f.row,state:{...state,exit:{status:'WAITING',exit_target_bps:'5',exit_deadline:4900}}});
 assert.equal(f.dialog.open,false);
 flow.update({...f.row,state:{...state,exit:{status:'COMPLETED_CONFIRMED'}}});
 flow.open('a');assert.equal(f.dialog.open,false);
});
test('unbound historical exit requires explicit original legacy terms, including decimal spelling',async()=>{
 const f=fixture(),field=value=>Object.assign(new EventTarget(),{value});
 const exitTarget=field('0'),legacyMinimum=field(''),legacyScope=field('');
 const flow=UI.createLaunchFlow({client:f.client,dialog:f.dialog,submit:f.submit,message:f.message,cancel:f.cancel,
  action:'launch-exit',exitTarget,legacyMinimum,legacyScope,onResult:r=>f.renders.push(r)});
 const state={status:'COMPLETED_CONFIRMED',intent:{id:'a',stepwise:{mode:'DN_PRIVATE_INDEPENDENT_V1'}},
  exit:{status:'NEW',legacy_exit_unbound:true}};
 flow.update({...f.row,state});flow.open('a');
 assert.equal(f.submit.disabled,true);
 legacyMinimum.value='-5.0';legacyMinimum.dispatchEvent(new Event('input'));
 assert.equal(f.submit.disabled,true);
 legacyScope.value='staged';legacyScope.dispatchEvent(new Event('change'));
 assert.equal(f.submit.disabled,false);
 const pending=flow.submit();assert.deepEqual(f.calls[0].body,{strategy_id:'a',confirmed:true,min_spread_bps:'-5.0',round_trip:true,staged_exit:true});
 f.resolve({});await pending;
});
test('actual markup replaces legacy page and forms with accessible compact native dialogs',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 assert.doesNotMatch(html,/strategy-detail|Лайв · открыть детали|ARM EXACT|id="check"|id="start"/);
 assert.match(html,/<dialog id="launch-modal" aria-labelledby="launch-title">/);assert.match(html,/id="launch-title">Подтверждаешь запуск\?/);
 assert.match(html,/<input id="positions-flat" name="positions_flat_confirmed" type="checkbox" required>/);assert.match(html,/Беру ответственность за существующие позиции и ордера/);
 const modal=html.split('<dialog id="launch-modal"')[1].split('</dialog>')[0];assert.doesNotMatch(modal,/password|passphrase|fee|ARM/);
 assert.match(html,/id="runtime-unlock"/);assert.match(html,/Обновить сохранённые подключения/);
});
