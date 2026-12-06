'use strict';
const test=require('node:test');const assert=require('node:assert/strict');
const ui=require('../funding_collector/live_ui/app.js');
const fs=require('node:fs');
test('new policy copy distinguishes directional prices, commissions and unguaranteed future funding',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 for(const copy of ['Комиссии — не фильтр входа','BUY — дешевле','SELL — дороже','будущим funding не гарантировано','без порога преимущества после комиссий'])assert.ok(html.includes(copy),copy);
 const css=fs.readFileSync('funding_collector/live_ui/style.css','utf8');
 assert.match(css,/\.entry-table-scroll\{[^}]*overflow-x:auto/);
 assert.match(css,/select\[size\]:not\(\[size="0"\]\)/);
});
test('search does not pin an unrelated selected instrument and preserves literal identity',()=>{
 const rows=[{symbol:'ETH',label:'Ethereum'},{symbol:'io:NVDA',label:'Nvidia',base:'NVDA'},{symbol:'XRP',label:'Ripple'}];
 assert.deepEqual(ui.filterMarketRows(rows,' nVd ','ETH').map(r=>r.symbol),['io:NVDA']);
 assert.deepEqual(ui.filterMarketRows(rows,'IO:nv').map(r=>r.symbol),['io:NVDA']);
 assert.deepEqual(ui.filterMarketRows(rows,'missing','ETH'),[]);
 assert.equal(ui.filterMarketRows(rows,'').length,3);
});
test('directional waiting is neutral, records fresh hedge and describes both waiting legs accurately',()=>{
 assert.equal(ui.statusText('WAITING'),'Ожидает благоприятный спред и допустимую цену лимитки');
 const text=ui.stepwiseSummary({status:'WAITING',phase:'READY',intent:{stepwise:{pricing_rule:'DIRECTIONAL_V1',total_target:'2',per_order_step:'1'}}});
 assert.doesNotMatch(text,/после затрат|покрывают|покрыты/);
 assert.match(ui.eventText('hedge_refreshed_after_fill'),/свеж|обновл/i);
});
