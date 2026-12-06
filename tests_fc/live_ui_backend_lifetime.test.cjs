'use strict';
const test=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
test('logout and legacy farming copy never promise that web exit stops backend',()=>{
 const js=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 assert.equal(/Authority ограничена TTL/.test(js),false,'no obsolete runtime expiry promise');
 assert.equal(/Backend может продолжать работу/.test(js),true,'logout failure explains backend continuity');
 assert.equal(/выход и блокировка прекращают действия/.test(html),false,'no logout stop promise');
 assert.equal(/старых сохранённых стратегий[^<]*900 секунд/.test(html),true,'bounded cycles explicitly legacy');
 assert.equal(/Выход из UI не останавливает backend/.test(html),true,'explicit browser/backend separation');
});
