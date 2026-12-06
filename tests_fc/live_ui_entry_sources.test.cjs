'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const ui=require('../funding_collector/live_ui/app.js');
const fs=require('node:fs');
test('Trade contains a collapsed manual read-only entry-source panel below strategies',()=>{
 const html=fs.readFileSync('funding_collector/live_ui/index.html','utf8');
 const trade=html.slice(html.indexOf('<div id="trade"'),html.indexOf('<div id="connections"'));
 assert.match(trade,/<details id="entry-sources">/);
 assert.ok(trade.indexOf('id="entry-sources"')>trade.indexOf('id="strategy-list"'));
 assert.match(trade,/<summary>Данные для входа<\/summary>/);
 assert.match(trade,/<button id="refresh-entry-sources" type="button"[^>]*>Обновить источники<\/button>/);
 assert.match(trade,/id="entry-sources-status" role="status"/);
 assert.match(trade,/id="entry-sources-host"/);
});
// Deliberately tiny DOM: any HTML sink fails rather than emulating a browser parser.
class Element {
 constructor(tag){this.tagName=tag;this.children=[];this._text='';this.attrs={};}
 set textContent(value){this._text=String(value);this.children=[];}
 get textContent(){return this._text+this.children.map(c=>c.textContent).join(' ');}
 set innerHTML(_){throw Error('HTML sink forbidden');}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this._text='';this.children=nodes;}
 setAttribute(k,v){this.attrs[k]=v;}
}
const doc={createElement:tag=>new Element(tag)};
const reply=data=>({ok:true,status:200,json:async()=>data});
test('client source GET is authenticated, explicit, single-flight and fenced across logout/relogin',async()=>{
 const calls=[];let resolve;
 const client=ui.createClient({fetch:async(path,options)=>{calls.push({path,options});if(path==='/api/auth/status')return reply({authenticated:true,csrf_token:'synthetic'});if(path==='/api/live/entry-sources')return new Promise(r=>resolve=r);return reply({csrf_token:'synthetic'});}});
 assert.equal(typeof client.entrySources,'function');
 await assert.rejects(client.entrySources(),/AUTH_REQUIRED/);assert.equal(calls.length,0);
 await client.bootstrap();await client.status();await client.markets('test');
 assert.equal(calls.filter(c=>c.path.includes('entry-sources')).length,0);
 const a=client.entrySources(),b=client.entrySources();assert.equal(a,b);
 assert.equal(calls.filter(c=>c.path.includes('entry-sources')).length,1);
 const req=calls.at(-1);assert.equal(req.path,'/api/live/entry-sources');assert.ok(!req.options.method||req.options.method==='GET');assert.equal(req.options.body,undefined);
 const rejected=assert.rejects(a,/STALE/);await client.logout();await client.login('synthetic');resolve(reply(fixture()));await rejected;
 const fresh=client.entrySources();resolve(reply(fixture()));assert.equal((await fresh).read_only,true);
});
test('manual panel lifecycle renders loading/error, suppresses old responses and resets on auth loss',async()=>{
 assert.equal(typeof ui.createEntrySourcePanel,'function');
 let resolve,reject,calls=0;const client={authenticated:true,generation:0,entrySources(){calls++;return new Promise((a,b)=>{resolve=a;reject=b;});}};
 const host=new Element('div'),status=new Element('p'),button=new Element('button');
 const panel=ui.createEntrySourcePanel({client,doc,host,status,button});assert.equal(calls,0);
 const first=panel.refresh();assert.equal(button.disabled,true);assert.match(status.textContent,/Загрузка/);panel.refresh();assert.equal(calls,1);
 reject(Error('OPERATION_REFUSED'));await first;assert.equal(button.disabled,false);assert.match(status.textContent,/Не удалось/);
 const old=panel.refresh();client.authenticated=false;client.generation++;panel.reset();assert.equal(host.textContent,'');resolve(fixture());await old;assert.equal(host.textContent,'');
 client.authenticated=true;client.generation++;const next=panel.refresh();resolve(fixture('stale'));await next;assert.match(host.textContent,/Устарело/);panel.reset();assert.equal(host.textContent,'');
});
test('cost listing identity is literal and distinct for same canonical HL asset',()=>{
 const data=fixture();data.sources.execution_cost.markets=['xyz','abc'].map(id=>({asset:'GOLD',venue:'HL',listing:{venue_symbol:id+':GOLD',builder_name:'trade['+id+']'}}));
 const host=new Element('div');ui.renderEntrySources(doc,host,data);
 assert.match(host.textContent,/HL · trade\[xyz\] · xyz:GOLD/);assert.match(host.textContent,/HL · trade\[abc\] · abc:GOLD/);
});
function descendants(el,tag){return el.children.flatMap(c=>[...(c.tagName===tag?[c]:[]),...descendants(c,tag)]);}
function fixture(state='ok'){
 return {version:1,read_only:true,sources:{funding:{state,url:'https://fund.thevsedefi.xyz/screener',as_of:'2026-01-02T03:04:05Z',truncated:true,limited:true,total_rows:42,rows:[{asset:'<img src=x onerror=alert(1)>',short_venue:'Core',long_venue:'RH',now_bps_hr:-0.25,usual_4d_bps_hr:0,period_4d_bps_hr:null,apr_4d_pct:0,execution_supported:true},{asset:'OTHER',short_venue:'A',long_venue:'B',execution_supported:false}]},execution_cost:{state,url:'https://rwa.perpetualpulse.xyz/xau-perp/100k',as_of:null,markets:[{asset:'XAU',venue:'LGT',market_open:false,current_bps:{'100000':0},reference_bps:{'100000':null}}]}}};
}

test('read-only source rendering uses literal rows, units, missing/zero costs, safe links and clear scope',()=>{
 assert.equal(typeof ui.renderEntrySources,'function');
 const host=new Element('div');ui.renderEntrySources(doc,host,fixture());
 const text=host.textContent;
 for(const expected of ['<img src=x onerror=alert(1)>','Core ↔ RH · нужна проверка аккаунтов','Только обзор','-0.25','Funding · годовое представление истории','bps/hr','100k','Медиана 7д','Рынок закрыт','as_of: —','Усечено upstream','Ограниченное покрытие'])assert.ok(text.includes(expected),expected);
 assert.equal(descendants(host,'img').length,0);
 const links=descendants(host,'a');assert.equal(links.length,2);
 for(const link of links){assert.equal(link.rel,'noopener noreferrer');assert.equal(link.target,'_blank');assert.ok(ui.entrySourceURL(link.href));}
 assert.ok(descendants(host,'td').some(td=>td.textContent==='0'));
 assert.ok(descendants(host,'td').some(td=>td.textContent==='—'));
});
test('source renderer exposes stale/unavailable/empty states and caps each funding group',()=>{
 assert.equal(typeof ui.renderEntrySources,'function');
 const host=new Element('div'),data=fixture('stale');
 data.sources.funding.rows=Array.from({length:25},(_,n)=>({asset:'ROW'+n,execution_supported:n<12}));
 ui.renderEntrySources(doc,host,data);
 assert.ok(host.textContent.includes('Устарело'));assert.ok(!host.textContent.includes('ROW10 '));
 assert.equal(descendants(host,'tbody')[1].children.length,10);
 assert.equal(descendants(host,'tbody')[2].children.length,10);
 data.sources.funding={state:'unavailable',rows:[],error:'<b>provider down</b>'};
 data.sources.execution_cost={state:'unavailable',markets:[]};
 ui.renderEntrySources(doc,host,data);
 assert.ok(host.textContent.includes('Недоступно'));assert.ok(host.textContent.includes('Нет строк'));
 assert.equal(descendants(host,'b').length,0);
});

test('entry-source numbers preserve missing, zero, signed values and reject coercion',()=>{
 assert.equal(typeof ui.entrySourceNumber,'function');
 assert.equal(ui.entrySourceNumber(null),'—');
 assert.equal(ui.entrySourceNumber(undefined),'—');
 assert.equal(ui.entrySourceNumber('0'),'—');
 assert.equal(ui.entrySourceNumber(NaN),'—');
 assert.equal(ui.entrySourceNumber(0),'0');
 assert.equal(ui.entrySourceNumber(-0.25),'-0.25');
});
test('entry-source links allow only supplied public source origins and paths',()=>{
 assert.equal(typeof ui.entrySourceURL,'function');
 assert.equal(ui.entrySourceURL('https://fund.thevsedefi.xyz/screener'),'https://fund.thevsedefi.xyz/screener');
 assert.equal(ui.entrySourceURL('https://rwa.perpetualpulse.xyz/xau-perp/100k'),'https://rwa.perpetualpulse.xyz/xau-perp/100k');
 for(const value of ['javascript:alert(1)','https://fund.thevsedefi.xyz.evil/screener','https://user@fund.thevsedefi.xyz/screener','https://fund.thevsedefi.xyz/other','<img src=x onerror=alert(1)>',null])assert.equal(ui.entrySourceURL(value),null);
});
