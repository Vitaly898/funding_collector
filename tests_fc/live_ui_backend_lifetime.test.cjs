'use strict';
const test=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
test('logout copy explains execution continues outside the browser',()=>{
 const js=fs.readFileSync('funding_collector/live_ui/app.js','utf8');
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 assert.equal(/Authority ограничена TTL/.test(js),false,'no obsolete runtime expiry promise');
 assert.equal(/Backend может продолжать работу/.test(js),true,'logout failure explains backend continuity');
 assert.equal(/выход и блокировка прекращают действия/.test(html),false,'no logout stop promise');
 assert.match(html,/Выход из браузера не останавливает исполнение/);
});
