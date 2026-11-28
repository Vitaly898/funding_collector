'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');
const {validateConnection,filterMarketRows}=require('../funding_collector/live_ui/app.js');
const core={deployment:'lighter-core-mainnet',account:'123',signer:'a'.repeat(64),api_key_index:'4'};
test('connection validation identifies the exact missing field without echoing values',()=>{
 assert.deepEqual(validateConnection(core),{...core,api_key_index:4});
 for(const [field,code] of [['account','CONNECTION_ACCOUNT'],['signer','CONNECTION_SIGNER'],['api_key_index','CONNECTION_API_INDEX']]){
  assert.throws(()=>validateConnection({...core,[field]:''},1),e=>e.message===code&&e.field===field&&e.leg===1);
 }
 for(const api_key_index of ['0','3','255','01','4.0','-1','secret-sentinel'])assert.throws(()=>validateConnection({...core,api_key_index}),e=>e.message==='CONNECTION_API_INDEX'&&!e.message.includes('secret-sentinel'));
 assert.throws(()=>validateConnection({...core,account:'0xwrong'}),/CONNECTION_ACCOUNT/);
 assert.throws(()=>validateConnection({...core,signer:'0x'+'b'.repeat(40)}),/CONNECTION_SIGNER/);
});
test('connection validation retains deployment-specific identities and never trims supplied tokens',()=>{
 const native={deployment:'hyperliquid-mainnet-native',account:'0x'+'1'.repeat(40),signer:'0x'+'2'.repeat(40),api_key_index:''};
 assert.equal(validateConnection(native).api_key_index,null);
 assert.throws(()=>validateConnection({...native,signer:native.account}),/CONNECTION_SIGNER/);
 assert.throws(()=>validateConnection({...core,account:' 123'}),/CONNECTION_ACCOUNT/);
 const extended={deployment:'extended-mainnet-starknet',account:'23',signer:'0xabc',api_key_index:''};
 assert.equal(validateConnection(extended).signer,'0xabc');
});
test('search is per-list, case-insensitive, preserves exact symbols and selected nonmatching row',()=>{
 const rows=[{symbol:'ETH',label:'ETH',base:'ETH',supported:true},{symbol:'kPEPE',label:'kPEPE',base:'kPEPE',supported:true},{symbol:'io:OAI',label:'io:OAI',base:'OAI',supported:false}];
 assert.deepEqual(filterMarketRows(rows,' pepe ','ETH'),[rows[0],rows[1]]);
 assert.deepEqual(filterMarketRows(rows,'oai',''),[rows[2]]);
 assert.deepEqual(filterMarketRows(rows,'unmatched',''),[]);
 assert.deepEqual(filterMarketRows(rows,'',''),rows);
 assert.deepEqual(rows.map(r=>r.symbol),['ETH','kPEPE','io:OAI']);
});
