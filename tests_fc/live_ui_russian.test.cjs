'use strict';
const {test}=require('node:test');const assert=require('node:assert/strict');
const fs=require('node:fs');const path=require('node:path');
const html=fs.readFileSync(path.join(__dirname,'../funding_collector/live_ui/index.html'),'utf8');
const app=require('../funding_collector/live_ui/app.js');
test('new strategy has Russian total and step fields, no manual pricing; raw diagnostics stays collapsed',()=>{
 for(const label of ['Первая биржа','Вторая биржа','Пара на первой бирже','Пара на второй бирже','Направление первой ноги','Общий объём','Размер заявки'])assert.ok(html.includes(label),label);
 assert.doesNotMatch(html,/name="(?:offset_pct|protection_bps|maker_fee_bps|taker_fee_bps|reserve_bps|min_entry_edge_bps)"/);
 assert.match(html,/<details id="execution-diagnostics"><summary>Технический журнал<\/summary><pre id="raw-state">/);
 assert.ok(!html.includes('Primary symbol'));
});
test('Russian presentation never exposes unknown internal status or event names',()=>{
 assert.equal(app.statusText('COMPLETED_CONFIRMED'),'Исполнено');
 assert.equal(app.eventText('primary_confirmed_trades'),'Подтверждены сделки на первой бирже');
 assert.equal(app.eventText('internal-new-event'),'Состояние обновлено');
 assert.equal(app.strategyName('browser-12345678-1234-1234-1234-123456789abc'),'browser');
 assert.equal(app.strategyName('dn-12345678-1234-1234-1234-123456789abc'),'Ручная стратегия');
});
