'use strict';
(function(root){
const liveErrors={
 runtime_locked:'Проверьте готовность ключей в Подключениях.',
 positions_not_flat:'На аккаунтах есть позиции. Сверьте позиции на биржах перед запуском.',
 open_orders_present:'На аккаунтах есть открытые ордера. Сверьте заявки на биржах перед запуском.',
 strategy_mismatch:'Стратегия изменилась. Обновите список и повторите действие.',
 strategy_running:'Стратегия работает. Сначала остановите исполнение.',
 archive_reconciliation_required:'Нужна ручная сверка истории предыдущей стратегии. Новый запуск заблокирован.'
};
function liveErrorText(error){return liveErrors[error.message]||(error.message==='RATE_LIMITED'?'Слишком часто. Подождите минуту.':'Операция отклонена. Обновите статус и проверьте подключения.');}
// Dialog ownership includes the actual strategy ID and authentication generation.
function createLaunchFlow({client,dialog,checkbox,submit,message,link,cancel,onResult,onPending=()=>{},action='launch'}){
 let row={},target=null,serial=0,pending=false;
 const launch=action==='launch';
 const known=id=>(row.strategies||[]).some(s=>s.id===id);
 const ready=()=>row.vaults?.length===2&&row.vaults.every(v=>v?.automatic_ready===true);
 function sync(){
  const locked=launch&&!ready();
  if(link)link.hidden=!locked;
  if(locked)message.textContent=liveErrors.runtime_locked;
  else if(message.textContent===liveErrors.runtime_locked)message.textContent='';
  submit.disabled=pending||!target||!known(target)||row.running===true||(launch&&(!checkbox.checked||locked));
 }
 function reset(){serial++;target=null;pending=false;if(checkbox)checkbox.checked=false;message.textContent='';if(dialog.open)dialog.close();sync();onPending(false);}
 function open(id){if(pending||!known(id)||row.running===true)return;reset();target=id;sync();dialog.showModal();}
 function update(value){row=value;if(target&&(!known(target)||row.running===true)){reset();return;}sync();}
 async function send(){
  sync();if(submit.disabled)return;
  const id=target,version=++serial,epoch=client.generation;
  const active=()=>version===serial&&epoch===client.generation&&client.authenticated&&target===id&&known(id);
  pending=true;sync();onPending(true);message.textContent=launch?'Проверка аккаунтов и запуск…':'Удаление стратегии…';
  try{
   const result=await client.mutate(action,launch?{strategy_id:id,positions_flat_confirmed:true}:{strategy_id:id,confirmed:true});
   if(active()){reset();onResult(result);}
  }catch(error){if(active()&&error.message!=='STALE'){if(error.message==='runtime_locked')row={...row,vaults:[]};message.textContent=liveErrorText(error);}}
  finally{if(version===serial){pending=false;sync();onPending(false);}}
 }
 if(checkbox)checkbox.addEventListener('change',sync);
 cancel.addEventListener('click',reset);
 dialog.addEventListener('cancel',event=>{event.preventDefault();reset();});
 dialog.addEventListener('close',()=>{if(!dialog.open&&target)reset();});
 return {open,update,reset,submit:send,get pending(){return pending;}};
}
function createClient({fetch:fetcher=root.fetch.bind(root),onAuth=()=>{}}={}){
 let authenticated=false,csrf='',generation=0,boot=null,poll=null,sourceFlight=null;
 const allowed=new Set(['configure','prepare','setup','check','start','lock','markets','quote','unlock-runtime','launch','delete-strategy']);
 function reset(){authenticated=false;csrf='';boot=null;poll=null;sourceFlight=null;onAuth(false);}
 async function request(path,body,epoch=generation,token=csrf,{signal,isCurrent=()=>true}={}){
  const options={credentials:'same-origin',redirect:'error',cache:'no-store',headers:{}};
  if(signal)options.signal=signal;
  if(body!==undefined){options.method='POST';options.headers={'Content-Type':'application/json','X-CSRF-Token':token};options.body=JSON.stringify(body);}
  const response=await fetcher(path,options);
  const data=await response.json();
  if(epoch!==generation||!isCurrent()||signal?.aborted)throw Error('STALE');
  if(response.status===401){if(path==='/api/auth/login')throw Error('LOGIN_FAILED');generation++;reset();throw Error('AUTH_REQUIRED');}
  if(!response.ok)throw Error(response.status===429?'RATE_LIMITED':response.status===409&&Object.hasOwn(liveErrors,data?.error)?data.error:'OPERATION_REFUSED');
  return data;
 }
 function bootstrap(){
  if(boot)return boot;
  const epoch=generation;
  const pending=request('/api/auth/status',undefined,epoch).then(data=>{
   authenticated=data.authenticated===true;csrf=data.csrf_token||'';onAuth(authenticated);return data;
  }).finally(()=>{if(boot===pending)boot=null;});
  boot=pending;return pending;
 }
 async function login(password){
  if(!csrf)await bootstrap();
  generation++;poll=null;sourceFlight=null;const epoch=generation;
  const data=await request('/api/auth/login',{password},epoch);
  authenticated=true;csrf=data.csrf_token;onAuth(true);return data;
 }
 async function logout(){
  const token=csrf;generation++;const epoch=generation;reset();
  return request('/api/auth/logout',{},epoch,token);
 }
 function status(){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  if(poll)return poll;
  const pending=request('/api/live/status').finally(()=>{if(poll===pending)poll=null;});poll=pending;return pending;
 }
 async function mutate(action,body){
  if(!allowed.has(action))throw Error('INVALID_PATH');
  if(!authenticated)throw Error('AUTH_REQUIRED');
  return request('/api/live/'+action,body);
 }
 async function markets(deployment){
  if(!authenticated)throw Error('AUTH_REQUIRED');
  return request('/api/live/markets/'+encodeURIComponent(deployment));
 }
 async function price(deployment,symbol,options={}){
  if(!authenticated)throw Error('AUTH_REQUIRED');
  return request('/api/live/price?deployment='+encodeURIComponent(deployment)+'&symbol='+encodeURIComponent(symbol),undefined,generation,csrf,options);
 }
 function entrySources(){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  if(sourceFlight)return sourceFlight;
  const pending=request('/api/live/entry-sources').finally(()=>{if(sourceFlight===pending)sourceFlight=null;});
  sourceFlight=pending;return pending;
 }
 return {bootstrap,login,logout,status,mutate,markets,price,entrySources,get authenticated(){return authenticated;},get generation(){return generation;}};
}
function createMarketLoader({client,onChange}){
 const flights=new Map(),versions=[0,0];let epoch=0;
 function reset(){epoch++;flights.clear();versions[0]++;versions[1]++;}
 async function load(n,deployment){
  const version=++versions[n],session=epoch;
  onChange(n,{status:'loading',rows:[]});
  // Only this venue is read. Pair compatibility remains quote's responsibility.
  const key=deployment;
  let pending=flights.get(key);
  if(!pending){pending=client.markets(deployment);flights.set(key,pending);}
  try{
   const result=await pending;
   if(session!==epoch||version!==versions[n])return;
   const rows=result.markets;
   onChange(n,{status:rows.length?'ready':'empty',rows});
  }catch(error){if(session===epoch&&version===versions[n])onChange(n,{status:'error',rows:[]});}
  finally{if(flights.get(key)===pending)flights.delete(key);}
 }
 return {load,reset};
}
function decimalInteger(value,max){
 if(typeof value!=='string'||!/^(0|[1-9][0-9]*)$/.test(value)||value.length>max.length||value.length===max.length&&value>max)throw Error('INVALID_INTEGER');
 return value;
}
function safeInteger(value){return Number(decimalInteger(value,'9007199254740991'));}
function validateConnection(data,leg=0){
 const fail=(code,field)=>{const error=Error(code);error.leg=leg;error.field=field;throw error;};
 const {deployment,account,signer}=data;
 const lighter=['lighter-core-mainnet','lighter-rh-mainnet'].includes(deployment);
 const extended=deployment==='extended-mainnet-starknet';
 const native=['hyperliquid-mainnet-native','entropy-mainnet-io','aster-mainnet'].includes(deployment);
 if(!lighter&&!extended&&!native)fail('CONNECTION_DEPLOYMENT','account');
 if(typeof account!=='string'||!(native?/^0x[0-9a-fA-F]{40}$/:/^(0|[1-9][0-9]*)$/).test(account))fail('CONNECTION_ACCOUNT','account');
 let api_key_index=null;
 if(lighter){
  try{api_key_index=safeInteger(data.api_key_index);}catch(_){fail('CONNECTION_API_INDEX','api_key_index');}
  if(api_key_index<4||api_key_index>254)fail('CONNECTION_API_INDEX','api_key_index');
 }
 const signerPattern=lighter?/^[0-9a-f]{64}$/:extended?/^0x[1-9a-f][0-9a-f]{0,63}$/:/^0x[0-9a-fA-F]{40}$/;
 if(typeof signer!=='string'||!signerPattern.test(signer)||native&&account.toLowerCase()===signer.toLowerCase())fail('CONNECTION_SIGNER','signer');
 return {deployment,account,signer,api_key_index};
}
function configErrorText(error){
 const side=error.leg===1?'Вторая биржа':'Первая биржа';
 const known={CONNECTION_ACCOUNT:side+': заполните корректный адрес или индекс аккаунта в «Подключениях».',CONNECTION_SIGNER:side+': сохраните торговый ключ в «Подключениях» — публичный ключ или отпечаток вычисляется автоматически.',CONNECTION_API_INDEX:side+': укажите номер API-ключа — целое число от 4 до 254 — в «Подключениях».',CONNECTION_DEPLOYMENT:'Выберите две поддерживаемые биржи.',STALE_QUOTE:'Проверка пары устарела. Нажмите «Проверить пару» и повторите создание.',INVALID_STEPWISE:'Укажите положительный общий объём и размер заявки не больше общего объёма, максимум 100 шагов.',INVALID_PAIR:'Выберите инструменты обеих бирж и заново рассчитайте цены.',RATE_LIMITED:'Слишком часто. Подождите минуту.',UNSUPPORTED_FARMING:'Для новых последовательных стратегий автоматические циклы недоступны.',INVALID_FARMING_BOUND:'Проверьте срок удержания, задержки и число автоматических циклов.',INVALID_FARMING_DELAY:'Минимальная задержка не должна превышать максимальную.',INVALID_FARMING_BUDGET:'Укажите положительные бюджеты оборота и комиссий.'};
 return known[error.message]||'Не удалось создать стратегию. Проверьте подключения, объём и лимиты. Если отказ повторяется, сообщите об ошибке; ключи и пароли не присылайте.';
}
function filterMarketRows(rows,query,selected=''){
 const term=String(query||'').trim().toLowerCase();
 return rows.filter(row=>[row.symbol,row.label,row.base].some(v=>String(v||'').toLowerCase().includes(term)));
}
function serializeSetupSecret(data,extended){
 return extended?{api_key:data.api_key,stark_private_key:data.stark_private_key,stark_public_key:data.stark_public_key,vault:decimalInteger(data.vault,'18446744073709551615')}:data.secret;
}
function serializeLeg(get){
 const deployment=get('deployment');
 const leg={identity:{deployment,account:get('account'),signer:get('signer'),api_key_index:deployment.startsWith('lighter-')?safeInteger(get('api_key_index')):null},symbol:get('symbol'),asset_id:safeInteger(get('asset_id')),max_quantity:get('max_quantity'),max_notional:get('max_notional'),max_slippage_bps:get('max_slippage_bps')};
 if(deployment==='extended-mainnet-starknet')leg.fee_rate_cap=get('fee_rate_cap');return leg;
}
async function logoutAndRefresh(client,onFailure){
 try{await client.logout();await client.bootstrap();}
 catch(error){if(error.message!=='STALE'&&!client.authenticated)onFailure();}
}
function buildSimpleConfig(common,identities,quote,feeCaps=[]){
 if(!quote||!Number.isFinite(quote.observed_at)||Date.now()/1000-quote.observed_at<0||Date.now()/1000-quote.observed_at>quote.max_age_seconds)throw Error('STALE_QUOTE');
 if(!Array.isArray(quote.legs)||quote.legs.length!==2)throw Error('INVALID_PAIR');
 const legs=quote.legs.map((leg,n)=>({identity:identities[n],symbol:leg.symbol,asset_id:leg.asset_id,max_quantity:common.quantity,max_notional:common.max_notional,max_slippage_bps:common.max_slippage_bps}));
 legs.forEach((leg,n)=>{if(leg.identity.deployment==='extended-mainnet-starknet')leg.fee_rate_cap=feeCaps[n];});
  const units=value=>{if(typeof value!=='string'||value.length>48||!/^(?:[0-9]+(?:\.[0-9]{1,18})?|\.[0-9]{1,18})$/.test(value))throw Error('INVALID_STEPWISE');const [a,b='']=value.split('.');return BigInt(a||'0')*10n**18n+BigInt(b.padEnd(18,'0'));};
  const total=units(common.quantity),step=units(common.per_order_step);
  if(step<=0n||step>total||(total+step-1n)/step>100n)throw Error('INVALID_STEPWISE');
  const policy={mode:'DN_PRIVATE_STEPWISE_PAIR_COST_V2',total_target:common.quantity,per_order_step:common.per_order_step,max_steps:100};
  // Costs are resolved and verified by the server, never guessed by the browser.
  return {version:2,legs,intent:{id:common.id,quantity:common.quantity,side:common.side,stepwise:policy},lifetime:Number(common.lifetime),poll_seconds:Number(common.poll_seconds)};
}
function entrySourceNumber(value){return typeof value==='number'&&Number.isFinite(value)?String(Number(value.toFixed(4))):'—';}
function entrySourceURL(value){
 // Only the two supplied pages are links; upstream row text is never markup.
 return ['https://fund.thevsedefi.xyz/screener','https://rwa.perpetualpulse.xyz/xau-perp/100k'].includes(value)?value:null;
}
function renderEntrySources(doc,host,data){
 host.replaceChildren();
 const el=(tag,text,parent=host)=>{const node=doc.createElement(tag);if(text!==undefined)node.textContent=text;parent.append(node);return node;};
 const num=entrySourceNumber,pct=v=>typeof v==='number'&&Number.isFinite(v)?num(v*100)+'%':'—';
 function source(title,value,url){
  const box=el('article');box.className='entry-source';el('h3',title,box);
  const link=el('a','Открыть источник',box);link.href=entrySourceURL(url);link.target='_blank';link.rel='noopener noreferrer';
  const s=value||{};
  el('p',({ok:'OK · снимок источника',stale:'Устарело',unavailable:'Недоступно'})[s.state]||'Состояние неизвестно',box);
  el('p','as_of: '+(s.as_of||'—'),box);
  if(s.error)el('p','Ошибка источника: '+s.error,box);
  if(s.truncated)el('p','Усечено upstream',box);
  if(s.limited)el('p','Ограниченное покрытие',box);
  return box;
 }
 function table(box,headers,rows,values){
  const wrap=el('div',undefined,box);wrap.className='entry-table-scroll';wrap.setAttribute('tabindex','0');
  const t=el('table',undefined,wrap),head=el('thead',undefined,t),tr=el('tr',undefined,head);
  headers.forEach(h=>el('th',h,tr));const body=el('tbody',undefined,t);
  rows.forEach(r=>{const row=el('tr',undefined,body);values(r).forEach(v=>el('td',v??'—',row));});
  if(!rows.length)el('p','Нет строк',box);
  return wrap;
 }
 const sources=data?.sources||{},cost=sources.execution_cost||{},fund=sources.funding||{};
 const c=source('RWAPulse · издержки',cost,'https://rwa.perpetualpulse.xyz/xau-perp/100k');
 el('p','Ограниченное покрытие: LGT / HL / EXT. RH отсутствует; Core не заменяет RH. Каждый актив и venue — отдельная строка, не эквивалент хеджа.',c);
 el('p','Taker all-in · 100k USD: текущий снимок и Медиана 7д, bps. Фиксированные 10k / 100k / 1m не масштабируются линейно и не являются ценами реальных ордеров. Maker-пара стратегии — не эти taker-издержки.',c);
 const label=el('label','Фильтр актива или venue',c),filter=el('input',undefined,label);filter.type='search';filter.autocomplete='off';filter.setAttribute('aria-label','Фильтр издержек');
 const count=el('p','',c),holder=el('div',undefined,c);
 const markets=Array.isArray(cost.markets)?cost.markets:[];
 function costs(){
  holder.replaceChildren();const term=String(filter.value||'').trim().toLowerCase();
  const venueLabel=r=>[r.venue,r.listing?.builder_name,r.listing?.venue_symbol].filter(Boolean).join(' · ');
  const rows=markets.filter(r=>[r.asset,venueLabel(r)].some(v=>String(v||'').toLowerCase().includes(term)));
  count.textContent='Показаны '+Math.min(rows.length,30)+' из '+rows.length+' · всего получено '+markets.length;
  table(holder,['Актив','Venue','Рынок','100k сейчас · bps','Медиана 7д · bps','as_of'],rows.slice(0,30),r=>[r.asset,venueLabel(r),r.market_open===false?'Рынок закрыт':r.market_open===true?'Открыт':'—',num(r.current_bps?.['100000']),num(r.reference_bps?.['100000']),r.as_of||'—']);
 }
 filter.oninput=costs;costs();
 const f=source('FundingScreener',fund,'https://fund.thevsedefi.xyz/screener');
 el('p','Funding · годовое представление истории (APR), не прогноз. NOW и период — bps/hr в указанном направлении; отрицательный NOW означает расход, не гарантированный carry. Usual 4д — усечённое историческое среднее.',f);
 const rows=Array.isArray(fund.rows)?fund.rows:[];
 function group(supported,title){
  const details=el('details',undefined,f);details.open=supported;el('summary',title,details);
  const all=rows.filter(r=>r.execution_supported===supported);
  el('p','Показаны '+Math.min(10,all.length)+' из '+all.length+' полученных · upstream всего '+num(fund.total_rows),details);
  table(details,['Актив','Шорт','Лонг','NOW · bps/hr','Usual 4д · bps/hr','Период 4д · bps/hr','APR истории · %','Покрытие 7д','Удержание 4д'],all.slice(0,10),r=>[r.asset,r.short_venue,r.long_venue,num(r.now_bps_hr),num(r.usual_4d_bps_hr),num(r.period_4d_bps_hr),num(r.apr_4d_pct),pct(r.coverage_7d),pct(r.held_4d)]);
 }
 group(true,'Core ↔ RH · нужна проверка аккаунтов');group(false,'Только обзор');
 el('p','Совпадение metadata и аккаунтов не гарантировано. Только ручной выбор: данные не заполняют стратегию и не разрешают вход.',f);
}
function createEntrySourcePanel({client,doc,host,status,button}){
 let version=0,pending=null;
 function reset(){version++;pending=null;host.replaceChildren();status.textContent='Источники ещё не загружены.';button.disabled=false;}
 function refresh(){
  if(pending)return pending;
  if(!client.authenticated)return Promise.resolve();
  const current=++version,epoch=client.generation;
  button.disabled=true;status.textContent='Загрузка источников…';
  const active=()=>current===version&&epoch===client.generation&&client.authenticated;
  const task=(async()=>{
   try{
    const data=await client.entrySources();
    if(!active())return;
    if(data?.version!==1||data.read_only!==true||!data.sources)throw Error('INVALID_SOURCE_DATA');
    renderEntrySources(doc,host,data);status.textContent='Снимки загружены. Время и актуальность указаны у каждого источника.';
   }catch(error){if(active()&&error.message!=='STALE'){host.replaceChildren();status.textContent='Не удалось загрузить источники. Попробуйте обновить ещё раз.';}}
   finally{if(current===version){button.disabled=false;pending=null;}}
  })();pending=task;return task;
 }
 return {refresh,reset};
}
function entryCostText(row){
 if(!row.entry_cost_policy)return '';
 if(row.entry_cost_policy.state==='VERIFIED'){
  if(row.checked===true)return 'Комиссии подтверждены сервером. Торговля требует отдельного разрешения LIVE; подтверждение комиссий само по себе не запускает заявки.';
  return 'Подтверждённые комиссии сохранены; нужна повторная проверка аккаунтов перед запуском.';
 }
 // Unknown states remain visibly unverified; the browser never authorizes trading.
 return 'Комиссии не подтверждены. Нажмите «Проверить аккаунты · без торговли». До подтверждения сервером запуск заблокирован.';
}
function buildFarmingPolicy(data){
 if(data.farming_enabled!=='on')return undefined;
 throw Error('UNSUPPORTED_FARMING');
}
function statusText(value,{running}={}){
 if(running===false&&['RUNNING','WAITING'].includes(value))return 'Остановлена · исполнение заблокировано';
 return ({WAITING:'Ожидает свежую ликвидность и допустимую цену лимитки',DONE:'Циклы завершены · обе ноги закрыты',NEW:'Готова к запуску',RUNNING:'Исполняется',UNKNOWN:'Результат неизвестен — нужна сверка',ATTENTION:'Требуется ручная сверка',COMPLETED_CONFIRMED:'Исполнено',CONFIGURED:'Настроена'})[value]||'Ожидает запуска';}
function stepwiseSummary(s){
 const policy=s.intent?.stepwise;if(!policy)return null;
 return 'Последовательный вход · общий объём '+policy.total_target+' · объём шага '+policy.per_order_step+' · '+statusText(s.status)+' · фаза '+s.phase;
}
// Native search results stay expanded until a valid option is confirmed.
function bindPairChoices(select,onChange){
 function collapse(){
  const option=select.selectedOptions[0];
  if(!select.disabled&&option&&!option.disabled&&option.value)select.size=0;
 }
 select.addEventListener('change',()=>{collapse();onChange();});
 // A click on the current option emits no change event.
 select.addEventListener('click',event=>{
  const target=event.target;
  if(target!==select&&(target.disabled||!target.value))return;
  collapse();
 });
}
function strategyName(id){const name=String(id||'').replace(/-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i,'');return !name||name==='dn'?'Ручная стратегия':name;}
function eventText(value){return ({hedge_refreshed_after_fill:'После полного исполнения первой заявки обновлены свежий стакан и защищённая цена IOC второй ноги',farming_created:'Созданы ограниченные автоматические циклы',opening_turnover_reserved:'Учтён лимит оборота открытия',both_legs_hedged_hold_started:'Обе ноги подтверждены; начался отсчёт удержания',write_ahead_close_primary:'Подготовлено reduce-only закрытие первой ноги',write_ahead_close_hedge:'Подготовлено reduce-only закрытие второй ноги',close_primary_ack_not_fill:'Ответ на закрытие первой ноги — это ещё не сделка',close_hedge_ack_not_fill:'Ответ на закрытие второй ноги — это ещё не сделка',close_primary_confirmed_trades:'Подтверждены сделки закрытия первой ноги',close_hedge_confirmed_trades:'Подтверждены сделки закрытия второй ноги',both_legs_confirmed_flat_done:'Обе ноги закрыты; циклы завершены',flat_random_delay_persisted:'Обе ноги закрыты; сохранена задержка перед следующим циклом',next_bounded_cycle:'Начат следующий ограниченный цикл',farming_requires_attention:'Циклы остановлены; нужна ручная сверка позиций и заявок',created:'Стратегия сохранена',reconciled_flat_baseline:'Проверены позиции и открытые заявки',reconciled_before_hedge:'Первый объём подтверждён; проверена вторая биржа',write_ahead_primary:'Подготовлена заявка на первой бирже',write_ahead_hedge:'Подготовлена встречная заявка на второй бирже',primary_ack_not_fill:'Первая биржа ответила на заявку — это ещё не сделка',hedge_ack_not_fill:'Вторая биржа ответила на заявку — это ещё не сделка',primary_confirmed_trades:'Подтверждены сделки на первой бирже',hedge_confirmed_trades:'Подтверждены сделки на второй бирже',unknown_primary:'Результат первой заявки неизвестен; повтор запрещён',unknown_hedge:'Результат второй заявки неизвестен; повтор запрещён',failure_requires_attention:'Исполнение остановлено: нужна ручная сверка',completed_confirmed_positions_remain_open:'Обе ноги исполнены; позиции остаются открытыми'})[value]||'Состояние обновлено';}
if(typeof module!=='undefined'&&module.exports)module.exports={bindPairChoices,createLaunchFlow,createEntrySourcePanel,renderEntrySources,entrySourceNumber,entrySourceURL,filterMarketRows,validateConnection,configErrorText,createMarketLoader,createClient,serializeSetupSecret,serializeLeg,logoutAndRefresh,buildSimpleConfig,buildFarmingPolicy,entryCostText,statusText,eventText,strategyName,stepwiseSummary};
if(typeof document==='undefined')return;
const $=id=>document.getElementById(id);
const sensitive=()=>document.querySelectorAll('input[type=password]');
function clearSecrets(){sensitive().forEach(el=>{el.value='';});}
let timer=null,uiEpoch=0,connectionsHydrated=false,connectionTarget=null,hydratingConnections=false;
let connectionEdited=[false,false],connectionVersion=[0,0];
function editConnection(n){connectionEdited[n]=true;connectionVersion[n]++;}
let vaultReadiness=[],migrationVersion=0,feeEdited=[false,false];
function closeMigration(){migrationVersion++;const f=$('runtime-unlock');delete f.dataset.pending;f.querySelector('button[type=submit]').disabled=false;$('connection-migration-modal').close();f.reset();$('runtime-status').textContent='';}
function needsMigration(){return savedConnections.every(Boolean)&&vaultReadiness.length===2&&vaultReadiness.some(v=>v?.automatic_ready===false);}
function openMigration(){if(!client.authenticated||!needsMigration())return;closeMigration();$('connection-migration-modal').showModal();$('runtime-unlock').elements.primary_passphrase.focus();}
let savedConnections=[null,null],connectionModalVersion=0,connectionSlot=0,connectionsKnown=false;
function restoreConnection(n){
 const identity=savedConnections[n],box=$('leg-'+n);
 hydratingConnections=true;
 try{
  const select=$(n?'hedge-deployment':'primary-deployment');
  if(identity&&select.value!==identity.deployment){select.value=identity.deployment;select.dispatchEvent(new Event('change'));}
  box.querySelectorAll('input').forEach(el=>{if(el.name==='fee_rate_cap'&&identity)return;el.value=identity&&['account','signer','api_key_index'].includes(el.name)?identity[el.name]??'':'';});
  $('strategy-fee-'+n).value=box.querySelector('[name=fee_rate_cap]').value;
  connectionEdited[n]=false;connectionVersion[n]++;connectionInfo(n);
 }finally{hydratingConnections=false;}
}
function closeConnection(){
 connectionModalVersion++;closeHelp();
 $('connection-modal').close();
 for(let n=0;n<2;n++)restoreConnection(n);
 $('connection-message').textContent='';
}
function chooseConnectionSlot(n){
 connectionSlot=n;
 for(let i=0;i<2;i++)$('leg-'+i).hidden=i!==n;
 $('connection-slot').value=String(n);
}
function openConnection(n=null,field=null){
 if(!connectionsKnown)return false;
 if(n===null)n=savedConnections.findIndex(identity=>!identity);
 if(n<0||savedConnections[n])return false;
 connectionModalVersion++;$('connection-message').textContent='';chooseConnectionSlot(n);
 $('connection-modal').showModal();
 const target=field==='signer'?$('setup-'+n).querySelector('button'):field?$('leg-'+n).querySelector('[name='+field+']'):$('connection-deployment-'+n);
 target?.focus();return true;
}
function renderConnections(identities,known=true){
 connectionsKnown=known;
 savedConnections=[identities?.[0]||null,identities?.[1]||null];
 const out=$('connection-list');out.replaceChildren();
 savedConnections.forEach((identity,n)=>{
  $('connection-slot').options[n].disabled=Boolean(identity);
  if(!identity)return;
  const card=document.createElement('article');card.className='connection-card';
  const title=document.createElement('h2');title.textContent=venues.find(v=>v[0]===identity.deployment)?.[1]||identity.deployment;
  const account=document.createElement('p');account.textContent=(identity.deployment.startsWith('lighter-')?'Account Index: ':'Аккаунт: ')+identity.account;
  const status=document.createElement('p');status.className='connection-saved';status.textContent=vaultReadiness[n]?.automatic_ready===true?'Сохранено · Готово к запуску':'Сохранено · ключ зашифрован';
  card.append(title,account,status);out.append(card);
 });
 if(!savedConnections.some(Boolean))out.textContent='Подключений пока нет. Создайте первое, чтобы настроить аккаунт и зашифровать торговый ключ.';
 $('migrate-connections').hidden=!needsMigration();const full=savedConnections.every(Boolean);$('create-connection').disabled=full||!known;
 $('connection-capacity').textContent=full?'Заняты оба слота. Поддерживаются два подключения; существующие ключи не заменяются.':'Доступно два слота подключения. Сохранение не проверяет аккаунт на бирже и не разрешает торговлю.';
}
$('migrate-connections').addEventListener('click',openMigration);
$('cancel-migration').addEventListener('click',closeMigration);
$('connection-migration-modal').addEventListener('cancel',e=>{e.preventDefault();closeMigration();});
$('create-connection').addEventListener('click',()=>openConnection());
$('cancel-connection').addEventListener('click',closeConnection);
$('connection-modal').addEventListener('cancel',event=>{event.preventDefault();closeConnection();});
$('connection-slot').addEventListener('change',()=>{connectionModalVersion++;clearSecrets();chooseConnectionSlot(Number($('connection-slot').value));$('connection-message').textContent='';});

function gate(auth){
 uiEpoch++;clearSecrets();$('message').textContent='';$('login-panel').hidden=auth;$('workspace').hidden=!auth;$('logout').hidden=!auth;
 clearTimeout(timer);
 if(!auth){feeEdited=[false,false];vaultReadiness=[];closeMigration();savedConnections=[null,null];closeConnection();renderConnections([],false);entrySourcePanel.reset();$('entry-sources').open=false;closeHelp();stream.reset();connectionsHydrated=false;connectionEdited=[false,false];connectionTarget=null;$('config-message').textContent='';$('config-connections').hidden=true;for(let n=0;n<2;n++)for(const field of ['account','signer','api_key_index'])$('leg-'+n).querySelector('[name='+field+']').value='';for(let n=0;n<2;n++)connectionInfo(n);$('strategy-modal').close();$('strategy-list').replaceChildren();cardsSignature='';launchFlow.update({});deleteFlow.update({});launchFlow.reset();deleteFlow.reset();$('strategies').hidden=false;invalidate(true);$('runtime-status').textContent='';$('entry-cost-status').textContent='';$('vault-state').textContent='';for(let n=0;n<2;n++){$('market-search-'+n).value='';$('market-search-status-'+n).textContent='';$('market-state-'+n).textContent='';}$('ledger').replaceChildren();$('raw-state').textContent='';$('accounts').replaceChildren();$('summary').textContent='Исполнение заблокировано';$('message').textContent='';}
}
const client=createClient({onAuth:gate});
const entrySourcePanel=createEntrySourcePanel({client,doc:document,host:$('entry-sources-host'),status:$('entry-sources-status'),button:$('refresh-entry-sources')});
const launchFlow=createLaunchFlow({client,dialog:$('launch-modal'),checkbox:$('positions-flat'),submit:$('confirm-launch'),message:$('launch-message'),link:$('launch-connections'),cancel:$('cancel-launch'),onResult:render});
const deleteFlow=createLaunchFlow({client,dialog:$('delete-modal'),submit:$('confirm-delete'),message:$('delete-message'),cancel:$('cancel-delete'),action:'delete-strategy',onResult:render});
$('launch-form').addEventListener('submit',event=>{event.preventDefault();launchFlow.submit();});
$('delete-form').addEventListener('submit',event=>{event.preventDefault();deleteFlow.submit();});
$('launch-connections').addEventListener('click',event=>{event.preventDefault();launchFlow.reset();openTab('connections');if(needsMigration())openMigration();else openConnection();});
$('refresh-entry-sources').addEventListener('click',()=>entrySourcePanel.refresh());
const venues=[['hyperliquid-mainnet-native','Hyperliquid · native'],['lighter-core-mainnet','Lighter · Core'],['lighter-rh-mainnet','Lighter · RH'],['entropy-mainnet-io','Entropy · io'],['aster-mainnet','Aster · Futures V3'],['extended-mainnet-starknet','Extended · Starknet']];
const fields=[['account','Адрес аккаунта'],['api_key_index','API key index · зарегистрированный слот Lighter']];
function connectionInfo(n){$('connection-info-'+n).textContent=$('leg-'+n).querySelector('[name=signer]').value||'Подключение ещё не сохранено.';}
// Help lives outside labels; popovers enter the top layer above scrolling dialogs.
let helpSerial=0,activeHelp=null,helpPinned=false;
function closeHelp(){
 if(activeHelp){activeHelp.tip.hidePopover();activeHelp.button.setAttribute('aria-expanded','false');}
 activeHelp=null;helpPinned=false;
}
function addHelp(host,text,control=null){
 const button=document.createElement('button'),tip=document.createElement('div');
 button.type='button';button.className='help-button';button.textContent='?';button.dataset.help=text;
 button.setAttribute('aria-label','Подсказка: '+(control?.labels?.[0]?.firstChild?.textContent?.trim()||host.dataset.helpCopy||'пояснение'));
 tip.id='field-help-'+(++helpSerial);tip.className='help-tooltip';tip.setAttribute('role','tooltip');tip.setAttribute('popover','manual');tip.textContent=text;
 button.setAttribute('aria-describedby',tip.id);button.setAttribute('aria-expanded','false');
 if(control)control.setAttribute('aria-describedby',[control.getAttribute('aria-describedby'),tip.id].filter(Boolean).join(' '));
 host.append(button,tip);
 let leaveTimer;
 function show(){
  clearTimeout(leaveTimer);
  if(activeHelp?.button!==button)closeHelp();
  tip.textContent=button.dataset.help;tip.showPopover();activeHelp={button,tip};button.setAttribute('aria-expanded','true');
  const anchor=button.getBoundingClientRect(),box=tip.getBoundingClientRect(),gap=8;
  activeHelp.anchor=anchor;
  tip.style.left=Math.max(gap,Math.min(anchor.right-box.width,innerWidth-box.width-gap))+'px';
  tip.style.top=Math.max(gap,Math.min(anchor.bottom+gap,innerHeight-box.height-gap))+'px';
 }
 button.addEventListener('pointerenter',event=>{if(event.pointerType!=='touch')show();});
 function leave(){leaveTimer=setTimeout(()=>{if(activeHelp?.button===button&&!helpPinned&&document.activeElement!==button)closeHelp();},150);}
 button.addEventListener('pointerleave',leave);
 tip.addEventListener('pointerenter',()=>clearTimeout(leaveTimer));
 tip.addEventListener('pointerleave',leave);
 button.addEventListener('focus',show);
 button.addEventListener('blur',()=>{if(activeHelp?.button===button)closeHelp();});
 button.addEventListener('click',()=>{if(activeHelp?.button===button&&helpPinned)closeHelp();else{show();helpPinned=true;}});
 return button;
}
function fieldHelp(label,text){
 const host=document.createElement('div');host.className='field-help';label.before(host);host.append(label);
 return addHelp(host,text,label.querySelector('input,select'));
}
 document.addEventListener('keydown',event=>{if(event.key==='Escape'&&activeHelp){event.preventDefault();event.stopImmediatePropagation();closeHelp();}},true);
 document.addEventListener('pointerdown',event=>{if(activeHelp&&!activeHelp.button.contains(event.target)&&!activeHelp.tip.contains(event.target))closeHelp();},true);
 document.addEventListener('scroll',()=>{if(activeHelp){const rect=activeHelp.button.getBoundingClientRect();if(rect.x!==activeHelp.anchor.x||rect.y!==activeHelp.anchor.y)closeHelp();}},true);
 window.addEventListener('resize',closeHelp);
 document.addEventListener('change',closeHelp);
 $('strategy-modal').addEventListener('close',closeHelp);
 document.querySelectorAll('[data-field-help]').forEach(hint=>{const label=hint.parentElement,text=hint.textContent;hint.remove();fieldHelp(label,text);});
 document.querySelectorAll('[data-help-copy]').forEach(hint=>{const text=hint.textContent;hint.textContent=hint.dataset.helpCopy+' ';addHelp(hint,text);});
 document.querySelectorAll('[data-help-for]').forEach(hint=>{fieldHelp($(hint.dataset.helpFor).parentElement,hint.textContent);hint.remove();});
function input(label,name,{password=false,required=true,value=''}={}){
 const wrap=document.createElement('label');wrap.textContent=label;
 const el=document.createElement('input');el.name=name;el.type=password?'password':'text';el.required=required;el.value=value;
 if(password){el.autocomplete='off';el.maxLength=1024;}else el.autocomplete='off';
 wrap.append(el);return wrap;
}
let marketRows=[[],[]],quoteData=null,marketGeneration=0;
function invalidate(markets=false){
 marketGeneration++;quoteData=null;$('save-config').disabled=true;$('quote-status').textContent='Пара ещё не проверена.';
 if(markets){marketLoader.reset();marketRows=[[],[]];for(let n=0;n<2;n++){$('pair-select-'+n).replaceChildren(new Option('Выберите инструмент',''));$('pair-select-'+n).disabled=true;$('retry-markets-'+n).hidden=true;stream.select(n,'',null);}}
}
function farmingAvailability(){
 const opt=$('farming-enabled');opt.disabled=true;opt.checked=false;
 $('farming-fields').disabled=true;
 $('farming-capability').textContent='Новые стратегии используют последовательный вход. Автоматические циклы недоступны; старые сохранённые стратегии не преобразуются.';
}
const deploymentPair=()=>({primary:$('primary-deployment').value,hedge:$('hedge-deployment').value});
const priceStates=[{status:'idle'},{status:'idle'}];
function renderPrice(n,state){const el=$('price-preview-'+n);el.textContent=root.FundingPrices.compactPriceText(state);el.classList.toggle('price-error',state.status==='error'||(state.status==='ready'&&el.textContent.includes('—')));}
const stream=root.FundingPrices.createPriceStream({client,onChange(n,state){priceStates[n]=state;renderPrice(n,state);}});
function syncPrice(n){const row=marketRows[n].find(r=>r.symbol===$('pair-select-'+n).value);stream.select(n,$(n?'hedge-deployment':'primary-deployment').value,row);}
document.addEventListener('visibilitychange',()=>stream.setVisible(!document.hidden));
$('strategy-modal').addEventListener('close',()=>{stream.setActive(false);});
// Refresh age/staleness locally, without network reads or changing execution quotes.
setInterval(()=>{if($('strategy-modal').open&&!document.hidden)priceStates.forEach((state,n)=>renderPrice(n,state));},1000);
function pairOptions(n){
 const select=$('pair-select-'+n);
 const selected=select.value,query=$('market-search-'+n).value.trim(),rows=filterMarketRows(marketRows[n],query);
 const retained=rows.some(row=>row.symbol===selected&&row.supported)?selected:'';
 select.replaceChildren(new Option('Выберите инструмент',''));
 rows.forEach(p=>{const o=new Option(p.label,p.symbol);o.disabled=!p.supported;o.title=p.reason||'';select.append(o);});
 // A search never chooses an asset. Native listbox exposes matches, including on touch.
 select.value=retained;
 select.size=query?Math.max(2,Math.min(5,rows.length+1)):0;
 if(selected!==retained){invalidate();syncPrice(n);}
 $('market-search-status-'+n).textContent=query?(rows.length?'Найдено: '+rows.length+'. Выберите инструмент в списке.':'Ничего не найдено. Выберите другой запрос.') : '';
}
const marketLoader=createMarketLoader({client,onChange(n,state){
 invalidate();marketRows[n]=state.rows;stream.select(n,'',null);
 const select=$('pair-select-'+n);select.disabled=state.status!=='ready';
 $('retry-markets-'+n).hidden=!['empty','error'].includes(state.status);
 if(state.status==='ready')pairOptions(n);
 else {$('market-search-'+n).value='';$('market-search-status-'+n).textContent='';select.replaceChildren(new Option(({loading:'Загрузка инструментов…',empty:'Нет доступных инструментов',error:'Не удалось загрузить инструменты'})[state.status],''));}
 $('market-state-'+n).textContent=({loading:'Загрузка инструментов…',ready:'',empty:'Биржа вернула пустой список. Попробуйте ещё раз.',error:'Не удалось получить публичный список. Старые данные не используются.'})[state.status];
}});
function loadLeg(n){return marketLoader.load(n,$(n?'hedge-deployment':'primary-deployment').value);}
const tabs=['trade','connections','diagnostics'];
function openTab(name){if($('connection-migration-modal').open)closeMigration();if($('connection-modal').open)closeConnection();clearSecrets();tabs.forEach(t=>{const active=t===name;$('tab-'+t).setAttribute('aria-selected',String(active));$('tab-'+t).tabIndex=active?0:-1;$(t).hidden=!active;});}
tabs.forEach((name,n)=>{const button=$('tab-'+name);button.addEventListener('click',()=>openTab(name));button.addEventListener('keydown',event=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)){event.preventDefault();const next=event.key==='Home'?0:event.key==='End'?2:(n+(event.key==='ArrowRight'?1:2))%3;openTab(tabs[next]);$('tab-'+tabs[next]).focus();}});});
for(let n=0;n<2;n++){
 const box=$('leg-'+n),select=$(n?'hedge-deployment':'primary-deployment');
 venues.forEach(([value,label])=>{const option=document.createElement('option');option.value=value;option.textContent=label;select.append(option);});
 select.value=n?'lighter-core-mainnet':'hyperliquid-mainnet-native';
 const connectionSelect=document.createElement('select');connectionSelect.id='connection-deployment-'+n;connectionSelect.setAttribute('aria-label',n?'Биржа второго аккаунта':'Биржа первого аккаунта');
 venues.forEach(([value,label])=>connectionSelect.append(new Option(label,value)));connectionSelect.value=select.value;
 const connectionLabel=document.createElement('label');connectionLabel.textContent='Биржа';connectionLabel.append(connectionSelect);box.append(connectionLabel);
 connectionSelect.addEventListener('change',()=>{select.value=connectionSelect.value;select.dispatchEvent(new Event('change'));});
 const title=document.createElement('p');title.className='connection-venue';box.append(title);
 fields.forEach(([name,label])=>{const wrap=input(label,name,{required:name!=='api_key_index'});wrap.querySelector('input').setAttribute('form','setup-'+n);box.append(wrap);});
 const signer=document.createElement('input');signer.name='signer';signer.type='hidden';box.append(signer);
 box.addEventListener('input',()=>{editConnection(n);});
 const hint=fieldHelp(box.querySelector('[name=api_key_index]').parentElement,'API key index — зарегистрированный слот ключа в аккаунте Lighter, не произвольное число. Укажите слот, к которому относится приватный API-ключ.');
 const setup=$('setup-'+n);box.append(setup);
 const advanced=document.createElement('details');advanced.id='connection-advanced-'+n;
 const advancedTitle=document.createElement('summary');advancedTitle.textContent='Дополнительные настройки Extended';advanced.append(advancedTitle,input('Лимит комиссии Extended · доля, например 0.0005','fee_rate_cap',{required:false}));box.append(advanced);
 const strategyAdvanced=document.createElement('details');strategyAdvanced.id='strategy-advanced-'+n;
 const strategyTitle=document.createElement('summary');strategyTitle.textContent='Лимит комиссии Extended · '+(n?'вторая нога':'первая нога');
 const strategyFee=input('Лимит комиссии Extended · доля, например 0.0005','extended_fee_'+n,{required:false});
 const strategyFeeInput=strategyFee.querySelector('input');strategyFeeInput.id='strategy-fee-'+n;
 strategyAdvanced.append(strategyTitle,strategyFee);$('config').append(strategyAdvanced);
 strategyFeeInput.addEventListener('input',()=>{feeEdited[n]=true;box.querySelector('[name=fee_rate_cap]').value=strategyFeeInput.value;});
 box.querySelector('[name=fee_rate_cap]').addEventListener('input',event=>{feeEdited[n]=true;strategyFeeInput.value=event.target.value;});
 const technical=document.createElement('details');technical.id='connection-details-'+n;
 const technicalTitle=document.createElement('summary');technicalTitle.textContent='Сохранённая техническая информация';
 const info=document.createElement('p');info.id='connection-info-'+n;technical.append(technicalTitle,info);box.append(technical);connectionInfo(n);
 setup.append(input('Выделенный торговый ключ · не ключ основного кошелька','secret',{password:true}));
 for(const [name,label,password] of [['api_key','API-ключ Extended',true],['stark_private_key','Закрытый Stark-ключ Extended',true],['stark_public_key','Публичный Stark-ключ Extended',false],['vault','Номер vault Extended · точное целое',false]])setup.append(input(label,name,{password}));
 setup.append(input('Новый пароль шифрования ключа · минимум 16 символов','passphrase',{password:true}));
 const button=document.createElement('button');button.type='submit';button.textContent='Сохранить подключение и зашифровать ключ';setup.append(button);
 function conditional(){
  connectionSelect.value=select.value;
  title.textContent=select.selectedOptions[0].textContent;
  const extended=select.value==='extended-mainnet-starknet',lighter=select.value.startsWith('lighter-');
  const account=box.querySelector('[name=account]');account.parentElement.firstChild.textContent=lighter?'Account Index · числовой индекс аккаунта Lighter':extended?'Номер аккаунта Extended':'Адрес аккаунта';account.inputMode=lighter||extended?'numeric':'text';
  setup.querySelector('[name=secret]').parentElement.firstChild.textContent=lighter?'Приватный API-ключ Lighter':'Выделенный торговый ключ · не ключ основного кошелька';
  hint.hidden=!lighter;advanced.hidden=!extended;strategyAdvanced.hidden=!extended;strategyFeeInput.disabled=!extended;strategyFeeInput.required=extended;connectionInfo(n);
  for(const [name,visible] of [['api_key_index',select.value.startsWith('lighter-')],['fee_rate_cap',extended]]){const el=box.querySelector('[name='+name+']');(el.closest('.field-help')||el.parentElement).hidden=!visible;el.disabled=!visible;el.required=visible;}
  for(const name of ['api_key','stark_private_key','stark_public_key','vault','secret']){const el=setup.querySelector('[name='+name+']'),visible=name==='secret'?!extended:extended;el.parentElement.hidden=!visible;el.disabled=!visible;el.required=visible;}
  if(!hydratingConnections)clearSecrets();
 }
 select.addEventListener('change',()=>{if(!hydratingConnections)editConnection(n);conditional();farmingAvailability();if(client.authenticated&&$('strategy-modal').open)loadLeg(n);else invalidate(true);});conditional();
}
farmingAvailability();
function values(form){return Object.fromEntries(new FormData(form));}
function take(form){const data=values(form);form.querySelectorAll('input[type=password]').forEach(el=>el.value='');return data;}
function textTable(headers,rows){
 const table=document.createElement('table'),thead=document.createElement('thead'),tr=document.createElement('tr');
 headers.forEach(v=>{const th=document.createElement('th');th.textContent=v;tr.append(th);});thead.append(tr);table.append(thead);
 const tbody=document.createElement('tbody');rows.forEach(row=>{const tr=document.createElement('tr');row.forEach(value=>{const td=document.createElement('td');td.textContent=String(value??'—');tr.append(td);});tbody.append(tr);});table.append(tbody);return table;
}
let cardsSignature='';

$('new-strategy').addEventListener('click',()=>{$('config-message').textContent='';$('config-connections').hidden=true;connectionTarget=null;$('strategy-modal').showModal();stream.setVisible(!document.hidden);stream.setActive(true);loadLeg(0);loadLeg(1);});
$('config-connections').addEventListener('click',()=>{$('strategy-modal').close();openTab('connections');openConnection(connectionTarget?.leg??null,connectionTarget?.field??null);});
$('prepare-connections').addEventListener('click',()=>openTab('connections'));
$('close-strategy').addEventListener('click',()=>{$('strategy-modal').close();});

function renderStrategies(row){
 const rows=row.strategies||[],signature=JSON.stringify([rows,row.running,row.state?.intent?.id]);
 $('new-strategy').disabled=Boolean(row.state||row.running);
 if(signature===cardsSignature)return;cardsSignature=signature;
 const out=$('strategy-list');out.replaceChildren();
 if(!rows.length){out.textContent='Стратегий пока нет. Соберите первую стратегию.';return;}
 rows.forEach(strategy=>{
  const card=document.createElement('article');card.className='strategy-card';
  const title=document.createElement('h2');title.textContent=strategyName(strategy.id);card.append(title);
  const markets=document.createElement('p');markets.textContent=strategy.legs.map(l=>(venues.find(v=>v[0]===l.deployment)?.[1]||l.deployment)+' · '+l.symbol).join(' ↔ ');card.append(markets);
  const state=document.createElement('p');state.textContent=statusText(strategy.status,{running:row.running})+' · '+(strategy.intent.side==='buy'?'Покупка на первой / продажа на второй':'Продажа на первой / покупка на второй')+' · объём '+strategy.intent.quantity;card.append(state);
  for(const leg of ['primary','hedge']){const p=document.createElement('p');p.textContent=(leg==='primary'?'Первая биржа':'Вторая биржа')+' · Прибыль: не рассчитана';card.append(p);}
  const actions=document.createElement('div');actions.className='actions';
  const active=row.running&&(!row.state?.intent?.id||row.state.intent.id===strategy.id);
  const live=document.createElement('button');live.type='button';live.textContent=active?'Остановить':'Запустить';live.disabled=Boolean(row.running&&!active);
  live.addEventListener('click',()=>{if(active)action(actions,()=>client.mutate('lock',{}),{errorText:liveErrorText});else{clearSecrets();deleteFlow.reset();launchFlow.open(strategy.id);}});
  const remove=document.createElement('button');remove.type='button';remove.className='secondary';remove.textContent='Удалить';remove.disabled=Boolean(row.running);remove.addEventListener('click',()=>{clearSecrets();launchFlow.reset();deleteFlow.open(strategy.id);});
  actions.append(live,remove);card.append(actions);out.append(card);
 });
 $('new-strategy').disabled=Boolean(row.state||row.running);
}
function render(row){
 launchFlow.update(row);deleteFlow.update(row);
 vaultReadiness=Array.isArray(row.vaults)?row.vaults:[];if(row.connections)renderConnections(row.connections.map((identity,n)=>vaultReadiness[n]?.configured===true?identity:null));
 for(let n=0;n<2;n++)if(!feeEdited[n]&&row.fee_rate_caps?.[n]!=null){const value=String(row.fee_rate_caps[n]);$('leg-'+n).querySelector('[name=fee_rate_cap]').value=value;$('strategy-fee-'+n).value=value;}
 if(!connectionsHydrated&&row.connections){
  hydratingConnections=true;
  try{row.connections.forEach((identity,n)=>{if(!identity||connectionEdited[n])return;const select=$(n?'hedge-deployment':'primary-deployment');if(select.value!==identity.deployment){select.value=identity.deployment;select.dispatchEvent(new Event('change'));}for(const field of ['account','signer','api_key_index'])$('leg-'+n).querySelector('[name='+field+']').value=identity[field]??'';connectionInfo(n);});}
  finally{hydratingConnections=false;}
  connectionsHydrated=true;
 }
 renderStrategies(row);
 $('raw-state').textContent=JSON.stringify(row.state?{intent_id:row.state.intent?.id,status:row.state.status,phase:row.state.phase,orders:row.state.orders,fills:row.state.fills,journal:row.state.journal,failure:row.state.failure}:null,null,2);
 $('summary').textContent=(row.running?'Работает':'Заблокировано')+' · '+(row.trading_enabled?'торговля разрешена':'торговля запрещена')+' · '+(row.checked?'аккаунты проверены':'нужна свежая проверка');
 $('entry-cost-status').textContent=entryCostText(row);
 $('vault-state').textContent=(row.vaults||[]).map((v,n)=>(n?'Вторая биржа':'Первая биржа')+': '+(v.configured?'ключ зашифрован':'ключ не настроен')).join(' · ');
 const out=$('ledger');out.replaceChildren();const s=row.state;
 if(!s){out.textContent='Нет сохранённой задачи. Здесь появятся подтверждённые сделки, комиссии и журнал.';return;}
 const title=document.createElement('h3');title.textContent=strategyName(s.intent?.id)+' · '+statusText(s.status);out.append(title);
 const p=document.createElement('p');p.textContent='Исполнено на первой: '+s.primary_filled+' · на второй: '+s.hedge_filled+' · Разница исполненных количеств (не оценка риска) '+s.residual_base+' · Комиссии '+Object.entries(s.fees_by_currency||{}).map(([k,v])=>v+' '+k).join(', ');out.append(p);
 const stepwise=stepwiseSummary(s);if(stepwise){const info=document.createElement('p');info.id='stepwise-progress';info.textContent=stepwise;out.append(info);}
 if(s.farming){
  const f=s.farming,info=document.createElement('p');info.id='farming-progress';
  const phases={OPENING:'Открытие',HOLDING:'Удержание',CLOSING_PRIMARY:'Закрытие первой ноги',CLOSING_HEDGE:'Закрытие второй ноги',DELAY:'Пауза между циклами',DONE:'Обе ноги закрыты'};
  info.textContent='Автоматические циклы · '+(phases[s.phase]||'Нужна сверка')+' · Цикл '+f.cycle+' / '+f.policy.max_cycles+' · Резерв оборота '+f.turnover_reserved+' / '+f.policy.max_turnover;
  const deadline=s.phase==='HOLDING'?f.hold_deadline:s.phase==='DELAY'?f.delay_deadline:null;
  if(deadline!=null)info.textContent+=' · Сохранённый срок: '+new Date(deadline*1000).toLocaleString('ru-RU');out.append(info);
  const closes=Object.entries(f.close_fills||{}).flatMap(([leg,rows])=>rows.map(r=>[leg==='primary'?'Первая биржа':'Вторая биржа',r.quantity,r.price,r.fee+' '+r.fee_currency]));
  if(closes.length){const h=document.createElement('h3');h.textContent='Подтверждённые сделки закрытия';out.append(h,textTable(['Биржа','Количество','Цена','Комиссия'],closes));}
 }
 const stamp=document.createElement('p');stamp.className='muted';stamp.textContent='Сохранённое наблюдение: '+(s.observed_at==null?'время неизвестно':new Date(s.observed_at*1000).toLocaleString('ru-RU'))+'. Это не текущая связь с биржей.';out.append(stamp);
 const analytics=document.createElement('div');analytics.className='pair';
 for(const label of ['primary','hedge']){
  const a=s.analytics?.[label],panel=document.createElement('article');panel.className='strategy-card';
  const h=document.createElement('h3');h.textContent=(label==='primary'?'Первая биржа':'Вторая биржа')+' · исполненные сделки';panel.append(h);
  const p=document.createElement('p');p.textContent='Средняя цена: '+(a?.average_price??'нет данных')+' · Исполненный объём: '+(a?.quantity??'нет данных');panel.append(p);
  const fee=document.createElement('p');fee.textContent='Уплаченные комиссии: '+(a?.fees_by_currency?Object.entries(a.fees_by_currency).map(([c,v])=>v+' '+c).join(' / '):'нет данных');panel.append(fee);
  const pnl=document.createElement('p');pnl.textContent='Прибыль: не рассчитана · Платежи финансирования: нет данных, не включены';panel.append(pnl);analytics.append(panel);
 }
 out.append(analytics);
 const fills=Object.entries(s.fills||{}).flatMap(([leg,rows])=>rows.map(f=>[leg==='primary'?'Первая биржа':'Вторая биржа',f.quantity,f.price,f.executed_at==null?'нет данных':new Date(f.executed_at*1000).toLocaleString('ru-RU'),f.fee+' '+f.fee_currency]));
 out.append(textTable(['Биржа','Количество','Цена','Время сделки (биржа)','Комиссия'],fills));
 const missingTime=document.createElement('p');missingTime.className='muted';missingTime.textContent='Если биржа не передала время сделки, показано «нет данных». Время событий ниже — время наблюдения, не исполнения.';out.append(missingTime);
 out.append(textTable(['№','Время','Событие'],(s.journal||[]).map(e=>[e.sequence,new Date(e.at*1000).toLocaleTimeString('ru-RU'),eventText(e.event)])));
}
function renderAccounts(row){
 const out=$('accounts');out.replaceChildren();
 (row.accounts||[]).forEach((a,n)=>{
  const h=document.createElement('h3');h.textContent=(n?'Вторая биржа':'Первая биржа')+' · регистрация '+(a.registration_valid?'подтверждена':'не подтверждена')+' · открытых ордеров: '+a.open_order_count;out.append(h);
  if(a.positions.length)out.append(textTable(['Фактическая позиция','Количество'],a.positions.map(p=>[p.symbol,p.quantity])));
  else {const p=document.createElement('p');p.textContent='Фактических позиций нет.';out.append(p);}
 });
 const time=document.createElement('p');time.className='muted';time.textContent='Проверка без торговли: '+new Date().toLocaleString('ru-RU')+'. Доступ к обоим ключам закрыт после чтения.';out.append(time);
}
async function poll(){
 const epoch=uiEpoch;
 try {const row=await client.status();if(epoch===uiEpoch)render(row);}catch(error){if(error.message!=='STALE'&&client.authenticated)$('message').textContent='Не удалось обновить статус. Проверьте соединение.';}
 if(epoch===uiEpoch&&client.authenticated)timer=setTimeout(poll,2000);
}
async function action(form,fn,{message=$('message'),errorText=null,onError=()=>{}}={}){
 const epoch=uiEpoch;const buttons=form.querySelectorAll('button');buttons.forEach(b=>b.disabled=true);message.textContent='Выполняется…';
 try{const result=await fn();if(epoch===uiEpoch){if(result?.mode)render(result);message.textContent='Операция выполнена.';}}
 catch(error){if(error.message!=='STALE'&&epoch===uiEpoch){message.textContent=errorText?errorText(error):error.message==='RATE_LIMITED'?'Слишком часто. Подождите минуту.':'Операция отклонена. Проверьте поля и доступ. Секреты не выводятся.';onError(error);}}
 finally{form.querySelectorAll('input[type=password]').forEach(el=>el.value='');buttons.forEach(b=>b.disabled=false);}
}
$('login').addEventListener('submit',event=>{
 event.preventDefault();const data=take(event.currentTarget);
 action(event.currentTarget,async()=>{await client.login(data.password);poll();});
});
$('logout').addEventListener('click',async()=>{
 clearSecrets();await logoutAndRefresh(client,()=>{gate(false);$('message').textContent='Связь потеряна. Authority ограничена TTL; проверьте сервер.';});
});
for(let n=0;n<2;n++){$('retry-markets-'+n).addEventListener('click',()=>loadLeg(n));bindPairChoices($('pair-select-'+n),()=>{invalidate();syncPrice(n);});$('market-search-button-'+n).addEventListener('click',()=>pairOptions(n));$('market-search-'+n).addEventListener('input',()=>pairOptions(n));$('market-search-'+n).addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();pairOptions(n);}});}
for(const name of ['side'])$('config').elements[name].addEventListener('input',()=>invalidate());
$('quote').addEventListener('click',async()=>{
 invalidate();const generation=marketGeneration,epoch=uiEpoch,common=values($('config'));
 $('quote-status').textContent='Проверка публичного рынка…';$('quote').disabled=true;
 try{const row=await client.mutate('quote',{...deploymentPair(),primary_symbol:$('pair-select-0').value,hedge_symbol:$('pair-select-1').value,side:common.side,offset_pct:'0',protection_bps:'50'});
  if(generation!==marketGeneration||epoch!==uiEpoch)return;
  quoteData=row;$('save-config').disabled=false;
  $('quote-status').textContent='Пара проверена · '+new Date(row.observed_at*1000).toLocaleTimeString('ru-RU')+' · действительно '+row.max_age_seconds+' с. Минимальный объём: '+row.legs.map(l=>l.min_size).join(' / ')+'. Шаг объёма: '+row.legs.map(l=>l.size_step).join(' / ')+'. Цены исполнения определяются заново для каждого шага; эта проверка их не фиксирует.';
 }catch(error){if(generation===marketGeneration&&epoch===uiEpoch)$('quote-status').textContent='Свежие цены недоступны или пара не поддерживается. Исполнение не подготовлено.';}
 finally{$('quote').disabled=false;}
});
$('config').addEventListener('submit',event=>{
 event.preventDefault();const common=values(event.currentTarget);
 action(event.currentTarget,()=>{
 const identities=[0,1].map(n=>{const box=$('leg-'+n),deployment=$(n?'hedge-deployment':'primary-deployment').value;return validateConnection({deployment,account:box.querySelector('[name=account]').value,signer:box.querySelector('[name=signer]').value,api_key_index:box.querySelector('[name=api_key_index]').value},n);});
 if(!$('config').checkValidity())throw Error('INVALID_STEPWISE');
 common.id=(common.label?common.label+'-':'dn-')+root.crypto.randomUUID();
 common.max_notional=$('max-notional').value;common.max_slippage_bps=$('max-slippage').value;common.lifetime=$('lifetime').value;common.poll_seconds=$('poll-seconds').value;
 const feeCaps=[0,1].map(n=>$('leg-'+n).querySelector('[name=fee_rate_cap]').value);
 const config=buildSimpleConfig(common,identities,quoteData,feeCaps),farming=buildFarmingPolicy(common,identities.map(i=>i.deployment));
 if(farming)config.farming=farming;
 return client.mutate('configure',{config}).then(row=>{$('strategy-modal').close();return row;});
 },{message:$('config-message'),errorText:configErrorText,onError(error){connectionTarget=['account','signer','api_key_index'].includes(error.field)&&[0,1].includes(error.leg)?{leg:error.leg,field:error.field}:null;$('config-connections').hidden=!connectionTarget;$('config-message').focus();}});
});
for(let n=0;n<2;n++)$('setup-'+n).addEventListener('submit',async event=>{
 event.preventDefault();const form=event.currentTarget;
 if(!client.authenticated||!$('connection-modal').open||connectionSlot!==n||savedConnections[n]||form.dataset.pending==='true')return;
 const data=take(form),epoch=uiEpoch,modalVersion=connectionModalVersion;
 const deployment=$(n?'hedge-deployment':'primary-deployment').value,box=$('leg-'+n),version=connectionVersion[n];
 const current=()=>epoch===uiEpoch&&modalVersion===connectionModalVersion&&version===connectionVersion[n]&&$('connection-modal').open&&connectionSlot===n;
 form.dataset.pending='true';const button=form.querySelector('button');button.disabled=true;
 $('connection-message').textContent='Сохранение…';
 try{
  const row=await client.mutate('prepare',{leg:n,deployment,account:box.querySelector('[name=account]').value,api_key_index:deployment.startsWith('lighter-')?safeInteger(box.querySelector('[name=api_key_index]').value):null,secret:serializeSetupSecret(data,deployment==='extended-mainnet-starknet'),passphrase:data.passphrase});
  if(epoch!==uiEpoch)return;
  const publish=current();
  if(publish){connectionEdited[n]=false;connectionsHydrated=false;}
  render(row);
  if(publish)closeConnection();
  else if(modalVersion===connectionModalVersion&&$('connection-modal').open&&connectionSlot===n)$('connection-message').textContent='Сохранено подключение для исходных данных. Новый черновик не сохранён; закройте окно, чтобы увидеть список.';
 }catch(error){if(current()&&error.message!=='STALE')$('connection-message').textContent='Не удалось сохранить подключение. Проверьте аккаунт, торговый ключ и пароль шифрования (не менее 16 символов). Секреты очищены.';}
 finally{delete form.dataset.pending;button.disabled=false;}
});
$('runtime-unlock').addEventListener('submit',async event=>{
 event.preventDefault();const form=event.currentTarget;
 if(!client.authenticated||!$('connection-migration-modal').open||form.dataset.pending==='true')return;
 const data=take(form),epoch=uiEpoch,version=migrationVersion;
 const current=()=>epoch===uiEpoch&&version===migrationVersion&&$('connection-migration-modal').open;
 form.dataset.pending='true';const button=form.querySelector('button[type=submit]');button.disabled=true;
 $('runtime-status').textContent='Обновление…';
 try{const row=await client.mutate('unlock-runtime',{passphrases:[data.primary_passphrase,data.hedge_passphrase]});if(current()){render(row);closeMigration();}}
 catch(error){if(current()&&error.message!=='STALE')$('runtime-status').textContent='Не удалось обновить подключения. Проверьте прежние пароли. Поля очищены.';}
 finally{if(version===migrationVersion){delete form.dataset.pending;button.disabled=false;}}
});
$('lock').addEventListener('click',()=>action($('lock-form'),()=>client.mutate('lock',{})));
clearSecrets();client.bootstrap().then(()=>{if(client.authenticated)poll();}).catch(()=>{$('message').textContent='Сервер недоступен. Обновите страницу.';});
})(typeof window!=='undefined'?window:globalThis);
