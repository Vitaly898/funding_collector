'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const html=fs.readFileSync(path.join(__dirname,'../funding_collector/live_ui/index.html'),'utf8');
test('Connections offers explicit creation and a persisted-identity list, with setup in a native dialog',()=>{
 assert.match(html,/<button[^>]*id="create-connection"[^>]*>Создать подключение<\/button>/);
 assert.match(html,/id="connection-list"/);
 assert.match(html,/<dialog[^>]*id="connection-modal"/);
 assert.ok(html.indexOf('id="connection-modal"')<html.indexOf('id="setup-0"'));
 assert.ok(html.indexOf('id="setup-1"')<html.indexOf('id="connection-message"'));
});
