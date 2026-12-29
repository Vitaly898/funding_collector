'use strict';
(function(root){
const liveErrors={
 exit_adapter_unsupported:'Выход недоступен: адаптер не подтвердил поддержку reduce-only лимиток, IOC, отмены и сверки сделок.',
 lighter_nonce_conflict:'Lighter вернул номер транзакции, уже зарезервированный для этого API-ключа. Нужна сверка истории. Заявки стратегии не отправлены.',
 execution_refused:'Исполнение остановлено. Проверьте журнал в разделе «Диагностика».',
 leverage_unavailable:'Не удалось прочитать или подтвердить плечо на обеих биржах. Заявки не отправлены. Проверьте настройки плеча выбранных рынков.',
 leverage_limit:'Выбранное плечо выше максимума рынка. Уменьшите плечо стратегии.',
 entropy_agent_name_mismatch:'Ключ Entropy зарегистрирован под другим именем. Для Entropy поддерживаются arb:entropy:io и funding-collector:entropy:io.',
 runtime_locked:'Проверьте готовность ключей в Подключениях.',
 positions_not_flat:'На аккаунтах есть позиции. Сверьте позиции на биржах перед запуском.',
 open_orders_present:'На аккаунтах есть открытые ордера. Сверьте заявки на биржах перед запуском.',
 strategy_mismatch:'Стратегия изменилась. Обновите список и повторите действие.',
 entry_decision_stale:'Попытка уже изменилась. Обновите карточку перед новым решением.',
 position_mismatch:'Позиция на бирже не совпадает с подтверждёнными сделками.',
 order_unconfirmed:'Исход заявки не подтверждён. При продолжении бот сверит ту же заявку.',
 quote_unavailable:'Не удалось выставить заявку в пределах защиты по цене.',
 close_incomplete:'Закрывающая IOC не исполнена. На бирже осталась позиция.',
 managed_custody_unavailable:'Подключение не готово к автоматическому запуску.',
 invalid_points_schedule:'Проверьте очередь пар, количество циклов и диапазоны удержания и паузы.',
  strategy_running:'Стратегия работает. Сначала остановите исполнение.',
  strategy_market_in_use:'Этот рынок на том же аккаунте уже используется другой стратегией.',
  strategy_account_in_use:'На этом аккаунте уже есть стратегия, которая не поддерживает совместную работу на разных рынках.',
 connection_in_use:'Подключение используется сохранённой стратегией. Сначала уберите его из стратегии или удалите саму стратегию.',
 connection_not_found:'Подключение уже удалено или изменилось. Обновите список.',
 connection_exists:'Такое подключение уже сохранено.',
 lighter_account_index_invalid:'Account Index — числовой индекс аккаунта Lighter, без пробелов и ведущих нулей. Адрес кошелька не подходит.',
 lighter_api_key_index_invalid:'API key index — номер зарегистрированного слота Lighter от 4 до 254.',
 lighter_private_key_invalid:'Приватный API-ключ Lighter: 64 шестнадцатеричных символа для ECDSA или 80 для Schnorr. Префикс 0x необязателен.',
 connection_password_invalid:'Проверьте пароль локального шифрования: нужно не менее 16 символов.',
 archive_reconciliation_required:'Нужна ручная сверка истории предыдущей стратегии. Новый запуск заблокирован.'
};
 function liveErrorText(error){return liveErrors[error.message]||(error.message==='RATE_LIMITED'?'Слишком часто. Подождите минуту.':'Операция отклонена. Обновите статус и проверьте подключения.');}
 function strategyRun(row,id){return row.strategy_runs?.[id]??row;}
 function evedexPair(row,id){
  const legs=row.strategies?.find(strategy=>strategy.id===id)?.legs??strategyRun(row,id).connections;
  return Boolean(legs?.some(leg=>(leg?.deployment??leg?.identity?.deployment)==='evedex-arbitrum-one'));
 }
 function canExit(row,id){
  const s=strategyRun(row,id).state;
 return s?.intent?.id===id&&s.status==='COMPLETED_CONFIRMED'&&s.intent.stepwise?.mode==='DN_PRIVATE_INDEPENDENT_V1'
  &&!['COMPLETED_CONFIRMED','ATTENTION','UNKNOWN'].includes(s.exit?.status);
}
function exitParameters(percent,previous,legacyBps='',legacyScope=''){
 if(previous?.exit_target_bps!=null)return {target_spread_bps:previous.exit_target_bps};
 if(previous?.legacy_exit_unbound){
  if(!['exit','round','staged'].includes(legacyScope)||!/^[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?$/.test(legacyBps)
   ||Math.abs(Number(legacyBps))>=10000||(legacyScope==='staged'&&![0,-5].includes(Number(legacyBps))))return null;
  return {min_spread_bps:legacyBps,round_trip:legacyScope!=='exit',staged_exit:legacyScope==='staged'};
 }
 if(previous&&previous.min_spread_bps==null)return null;
 if(previous)return {min_spread_bps:previous.min_spread_bps,round_trip:Boolean(previous.entry_basis),staged_exit:Boolean(previous.staged_exit)};
 const target=shiftDecimal(String(percent).trim(),2);
 return target!=null&&/^-?\d{1,4}(?:\.\d+)?$/.test(target)?{target_spread_bps:target}:null;
}
function pointsMode(policy){return policy?.pricing_rule==='POINTS_V1';}
function targetPercent(bps){
 const percent=shiftDecimal(bps,-2);
 return percent==null?`${bps} б.п.`:percent.replace('.',',')+'%';
}
function bookSourceText(data,now=Date.now()/1000){
 return ['primary','hedge'].map((leg,n)=>{
  const book=data?.[leg],name=n?'Вторая':'Первая';
  if(book?.observed_at==null||!['ws','rest'].includes(book.source))return `${name}: нет свежих данных`;
  const age=Math.max(0,Math.floor(now-book.observed_at));
  return `${name}: ${book.source.toUpperCase()}, ${age} с назад${now>book.fresh_until?' (устарел)':''}`;
 }).join(' · ');
}
function fundingReasons(monitor){
 const usd=value=>value==null?'нет данных':dollars(Number(value));
 const text={
  income_drop_30pct:`Чистый доход упал минимум на 30%: на старте ${usd(monitor.start_usd_hr)}/ч, сейчас ${usd(monitor.current_usd_hr)}/ч при том же объёме.`,
  negative_current:`Чистый фандинг пары стал отрицательным: ${usd(monitor.current_usd_hr)}/ч при исходном объёме.`,
  negative_hour:`Среднее за полный час ${usd(monitor.average_1h_usd_hr)}/ч и текущая ставка отрицательны. Можно начать выход.`,
  loss_8h:`За следующие 8 часов возможен расход ${usd(monitor.loss_8h_usd)} при удерживаемом объёме. Это выше порога ${usd(monitor.loss_threshold_usd)}, зафиксированного на старте.`
 };
 return monitor.warnings.map(w=>text[w.code]).filter(Boolean);
}
function exitThresholdText(params){
 if(!params)return 'Введите цель в процентах между −100 и +100.';
 const {target_spread_bps,min_spread_bps,round_trip,staged_exit}=params;
 if(target_spread_bps!=null)return `Выход при S ≤ ${targetPercent(target_spread_bps)}, где S = (цена шорта / цена лонга − 1) × 100%. Через час бот отменит и сверит лимитку, затем закроет подтверждённый остаток по рынку.`;
 const scope=round_trip?'Порог за весь круг до комиссий: ':'Порог выхода до комиссий: ';
 if(!staged_exit)return scope+spreadPercent(min_spread_bps)+'. Порог не меняется со временем.';
 return scope+(Number(min_spread_bps)===-5
  ?'−0,05% сразу, через 5 минут −0,10%.'
  :'0% первые 5 минут, затем −0,05%, с 15-й минуты −0,10%.');
}
function targetExitProgress(exit,running,now=Date.now()/1000){
 if(exit?.exit_target_bps==null||exit.status==='COMPLETED_CONFIRMED')return null;
 const left=Math.max(0,Math.ceil(exit.exit_deadline-now));
 const quantity=`Осталось на первой / второй ноге: ${exit.remaining_primary??'—'} / ${exit.remaining_hedge??'—'}.`;
 const target=`Цель: S ≤ ${targetPercent(exit.exit_target_bps)}.`;
 const event=exit.journal?.at(-1)?.event;
 if(!running||['ATTENTION','UNKNOWN'].includes(exit.status)){
  const reason=exit.failure?` (${exit.failure.stage??'исполнение'}: ${exit.failure.code})`:'';
  let detail='';
  if(Object.hasOwn(hedgeStops,event)){
   detail=` ${hedgeStops[event]} Разница закрытых объёмов: ${String(exit.residual_base??'—').replace(/^-/,'')}.`;
  }else if(event==='primary_terminal_unverified')detail=' Итог первой IOC не подтверждён.';
  else if(event==='exit_maker_cancel_requires_attention')detail=' После попыток отмены лимитка остаётся открытой. Нужна ручная сверка.';
  return `${target} ${quantity} Выход остановлен${reason}.${detail} Сверьте статус и сделки.`;
 }
 const clock=left?`До перехода к рынку: ${Math.floor(left/60)} мин ${left%60} с.`:'Срок истёк.';
 let action='';
 if(['primary_reconciliation_pending','hedge_reconciliation_pending'].includes(event))action=' Бот сверяет прежнюю IOC. Дубликат не отправляется.';
 else if(event==='waiting_exit_books')action=' Бот ждёт свежие стаканы.';
 else if(!left)action=' Бот сверяет заявки и закрывает остаток по рынку.';
 return `${target} ${clock}${action} ${quantity}`;
}
// Dialog ownership includes the actual strategy ID and authentication generation.
function createLaunchFlow({client,dialog,checkbox,submit,message,link,cancel,onResult,onPending=()=>{},action='launch',exitTarget,legacyMinimum,legacyScope,onOpen}){
 let row={},target=null,serial=0,pending=false;
 const launch=action==='launch',exit=action==='launch-exit';
 const known=id=>(row.strategies||[]).some(s=>s.id===id)&&(!exit||canExit(row,id))
  &&(!launch||!['ENTRY_PAUSED','ENTRY_FINISHED'].includes(strategyRun(row,id).state?.status));
  const ready=()=>{const vaults=strategyRun(row,target).vaults;return vaults?.length===2&&vaults.every(v=>v?.automatic_ready===true);};
 function closingTerms(state){
  if(evedexPair(row,target))return {exit_mode:'evedex_market'};
  return pointsMode(state?.intent?.stepwise)?{exit_mode:'points'}:
   exitParameters(exitTarget.value,state?.exit,legacyMinimum?.value,legacyScope?.value);
 }
 function sync(){
  const locked=(launch||exit)&&!ready();
  if(link)link.hidden=!locked;
  if(locked)message.textContent=liveErrors.runtime_locked;
  else if(message.textContent===liveErrors.runtime_locked)message.textContent='';
   submit.disabled=pending||!target||!known(target)||strategyRun(row,target).running===true||locked||(launch&&!checkbox.checked);
  if(exit){
   const previous=strategyRun(row,target).state?.exit;
    cancel.disabled=pending;exitTarget.disabled=pending||Boolean(previous)||evedexPair(row,target)||pointsMode(strategyRun(row,target).state?.intent?.stepwise);
   if(legacyMinimum)legacyMinimum.disabled=pending||!previous?.legacy_exit_unbound;
   if(legacyScope)legacyScope.disabled=pending||!previous?.legacy_exit_unbound;
    if(!closingTerms(strategyRun(row,target).state))submit.disabled=true;
  }
 }
 function reset(){serial++;target=null;pending=false;if(checkbox)checkbox.checked=false;message.textContent='';if(dialog.open)dialog.close();sync();onPending(false);}
  function open(id){if(pending||!known(id)||strategyRun(row,id).running===true)return;reset();target=id;dialog.showModal();onOpen?.(strategyRun(row,id).state,evedexPair(row,id));sync();}
  function update(value){
   const previous=strategyRun(row,target).state?.exit;
   row=value;
   const run=strategyRun(row,target),next=run.state?.exit;
   const changed=exit&&(Boolean(next)!==Boolean(previous)||next?.exit_deadline!==previous?.exit_deadline
    ||next?.exit_target_bps!==previous?.exit_target_bps||next?.min_spread_bps!==previous?.min_spread_bps);
   if(target&&(changed||!known(target)||run.running===true)){reset();return;}sync();
  }
 async function send(){
  sync();if(submit.disabled)return;
  const id=target,version=++serial,epoch=client.generation;
  const active=()=>version===serial&&epoch===client.generation&&client.authenticated&&target===id&&known(id);
  pending=true;sync();onPending(true);
  message.textContent=launch?'Проверка аккаунтов и запуск…':exit?'Запуск алгоритма выхода…':'Удаление стратегии…';
  const body=launch?{strategy_id:id,positions_flat_confirmed:true}:{strategy_id:id,confirmed:true};
    if(exit)Object.assign(body,closingTerms(strategyRun(row,id).state));
  try{
   const result=await client.mutate(action,body);
   if(active()){reset();onResult(result);}
  }catch(error){if(active()&&error.message!=='STALE'){if(error.message==='runtime_locked')row={...row,vaults:[]};message.textContent=liveErrorText(error);}}
  finally{if(version===serial){pending=false;sync();onPending(false);}}
 }
 if(checkbox)checkbox.addEventListener('change',sync);
 if(exitTarget)exitTarget.addEventListener('input',sync);
 if(legacyMinimum)legacyMinimum.addEventListener('input',sync);
 if(legacyScope)legacyScope.addEventListener('change',sync);
 cancel.addEventListener('click',reset);
 dialog.addEventListener('cancel',event=>{event.preventDefault();if(!exit||!pending)reset();});
 dialog.addEventListener('close',()=>{if(!dialog.open&&target)reset();});
 return {open,update,reset,submit:send,get pending(){return pending;}};
}
function createClient({fetch:fetcher=root.fetch.bind(root),onAuth=()=>{}}={}){
 let authenticated=false,csrf='',generation=0,boot=null,poll=null,sourceFlight=null;
   const allowed=new Set(['configure','prepare','setup','check','start','lock','stop-strategy','markets','quote','unlock-runtime','unlock-connection','launch','launch-points','save-convergence','launch-convergence','resume-convergence','save-restart','launch-exit','entry-decision','delete-strategy','inspect-leverage','delete-connection','update-connection','connection-positions']);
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
 function spreadHistory(pair,signal){
   if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
   return request('/api/live/spread-history?'+new URLSearchParams(pair),undefined,generation,csrf,{signal});
 }
 function entrySources(){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  if(sourceFlight)return sourceFlight;
  const pending=request('/api/live/entry-sources').finally(()=>{if(sourceFlight===pending)sourceFlight=null;});
  sourceFlight=pending;return pending;
 }
 function tradeHistory(id){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  return request('/api/live/history'+(id===undefined?'':'?strategy_id='+encodeURIComponent(id)));
 }
 function historyStats(start,end,deployment){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  const query=new URLSearchParams({start,end});
  if(deployment)query.set('deployment',deployment);
  return request('/api/live/history/stats?'+query);
 }
 function portfolio(days,signal){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  return request('/api/live/portfolio?days='+days,undefined,generation,csrf,{signal});
 }
 function pointsCost(id){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  return request('/api/live/points-cost?strategy_id='+encodeURIComponent(id));
 }
 function captureHistoryBalances(deployment){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  return request('/api/live/history/snapshot',deployment?{deployment}:{});
 }
 function deleteTradeHistory(id){
  if(!authenticated)return Promise.reject(Error('AUTH_REQUIRED'));
  return request('/api/live/history/delete',{strategy_id:id,confirmed:true});
 }
  function positionFunding(id){return request('/api/live/position-funding'+(id?'?strategy_id='+encodeURIComponent(id):''));}
  return {bootstrap,login,logout,status,mutate,markets,price,spreadHistory,entrySources,tradeHistory,historyStats,captureHistoryBalances,deleteTradeHistory,positionFunding,portfolio,pointsCost,get authenticated(){return authenticated;},get generation(){return generation;}};
}
function createMarketLoader({client,onChange}){
 const flights=new Map(),versions=[0,0];let epoch=0;
 function reset(){epoch++;flights.clear();versions[0]++;versions[1]++;}
 async function load(n,deployment){
  const version=++versions[n],session=epoch;
  if(!deployment){onChange(n,{status:'idle',rows:[]});return;}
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
function isUsdtFutures(deployment){return ['binance-usdm-mainnet','bybit-linear-mainnet'].includes(deployment);}
function validateConnection(data,leg=0){
 const fail=(code,field)=>{const error=Error(code);error.leg=leg;error.field=field;throw error;};
 const {deployment,account,signer}=data;
 const lighter=['lighter-core-mainnet','lighter-rh-mainnet'].includes(deployment);
  const extended=deployment==='extended-mainnet-starknet';
  const evedex=deployment==='evedex-arbitrum-one';
 const native=['hyperliquid-mainnet-native','entropy-mainnet-io','aster-mainnet'].includes(deployment);
  if(!lighter&&!extended&&!native&&!evedex&&!isUsdtFutures(deployment))fail('CONNECTION_DEPLOYMENT','account');
  if(typeof account!=='string'||!(evedex||deployment==='binance-usdm-mainnet'?/^[A-Za-z0-9_-]{1,80}$/:native?/^0x[0-9a-fA-F]{40}$/:deployment==='bybit-linear-mainnet'?/^[1-9][0-9]{0,20}$/:/^(0|[1-9][0-9]*)$/).test(account))fail('CONNECTION_ACCOUNT','account');
 let api_key_index=null;
 if(lighter){
  try{api_key_index=safeInteger(String(data.api_key_index));}catch(_){fail('CONNECTION_API_INDEX','api_key_index');}
  if(api_key_index<4||api_key_index>254)fail('CONNECTION_API_INDEX','api_key_index');
 }
 const signerPattern=lighter||isUsdtFutures(deployment)?/^[0-9a-f]{64}$/:extended?/^0x[1-9a-f][0-9a-f]{0,63}$/:/^0x[0-9a-fA-F]{40}$/;
 if(typeof signer!=='string'||!signerPattern.test(signer)||native&&account.toLowerCase()===signer.toLowerCase())fail('CONNECTION_SIGNER','signer');
 return {deployment,account,signer,api_key_index};
}
function configErrorText(error){
 if(['invalid_points_schedule','strategy_running'].includes(error.message))return liveErrors[error.message];
 if(error.message==='INVALID_TARGETS')return 'Укажите цели входа и выхода в процентах между −100 и +100.';
 if(error.message==='CONSENT_REQUIRED')return 'Перед запуском подтвердите проверку позиций и заявок.';
 if(error.message==='INVALID_ENTRY_THRESHOLD')return 'Укажи минимальный спред от 0% до 100% (не включая 100%).';
 const side=error.leg===1?'Вторая биржа':'Первая биржа';
 const known={CONNECTION_ACCOUNT:side+': заполните корректный адрес или индекс аккаунта в «Подключениях».',CONNECTION_SIGNER:side+': сохраните торговый ключ в «Подключениях» — публичный ключ или отпечаток вычисляется автоматически.',CONNECTION_API_INDEX:side+': укажите номер API-ключа — целое число от 4 до 254 — в «Подключениях».',CONNECTION_DEPLOYMENT:'Выберите две поддерживаемые биржи.',STALE_QUOTE:'Проверка пары устарела. Нажмите «Проверить пару» и повторите создание.',INVALID_STEPWISE:'Укажите положительный общий объём и размер заявки не больше общего объёма.',INVALID_PAIR:'Выберите инструменты обеих бирж и заново рассчитайте цены.',RATE_LIMITED:'Слишком часто. Подождите минуту.',UNSUPPORTED_FARMING:'Для новых последовательных стратегий автоматические циклы недоступны.',INVALID_FARMING_BOUND:'Проверьте срок удержания, задержки и число автоматических циклов.',INVALID_FARMING_DELAY:'Минимальная задержка не должна превышать максимальную.',INVALID_FARMING_BUDGET:'Укажите положительные бюджеты оборота и комиссий.'};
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
function compareFeeCaps(a,b){
 // Compare saved fractional caps exactly, including scientific notation.
 // A decimal exponent changes the magnitude, never the coefficient digits.
 function parts(value){
  const match=/^\+?(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(String(value));
  if(!match||!(match[1]||match[2]))throw Error('INVALID_PAIR');
  const raw=match[1]+(match[2]||''),first=raw.search(/[1-9]/);
  return first<0?null:{power:BigInt(match[1].length-first)+BigInt(match[3]||0),digits:raw.slice(first).replace(/0+$/,'')};
 }
 const left=parts(a),right=parts(b);
 if(!left||!right)return Number(Boolean(left))-Number(Boolean(right));
 if(left.power!==right.power)return left.power<right.power?-1:1;
 return left.digits===right.digits?0:left.digits<right.digits?-1:1;
}
function buildSimpleConfig(common,identities,quote,feeCaps=[],selectedMarkets){
 if(!quote)throw Error('INVALID_PAIR');
 if(!Array.isArray(quote.legs)||quote.legs.length!==2)throw Error('INVALID_PAIR');
 if(selectedMarkets&&!quote.legs.every((leg,n)=>{
  const selected=selectedMarkets[n];
  return selected&&leg.public_symbol===selected.symbol&&leg.asset_id!=null&&String(leg.asset_id)===String(selected.asset_id);
 }))throw Error('INVALID_PAIR');
 const legs=quote.legs.map((leg,n)=>({identity:identities[n],symbol:leg.symbol,asset_id:leg.asset_id,max_quantity:common.quantity,max_notional:common.max_notional,max_slippage_bps:common.max_slippage_bps}));
 legs.forEach((leg,n)=>{
  if(leg.identity.deployment==='extended-mainnet-starknet'){
   const cap=feeCaps[n];
    leg.fee_rate_cap=(common.farm_mode==='points'||common.history_entry_pct!==undefined)&&(cap==null||cap===''||compareFeeCaps(cap,'0.0005')>0)?'0.0005':cap;
  }
 });
  const units=value=>{if(typeof value!=='string'||value.length>48||!/^(?:[0-9]+(?:\.[0-9]{1,18})?|\.[0-9]{1,18})$/.test(value))throw Error('INVALID_STEPWISE');const [a,b='']=value.split('.');return BigInt(a||'0')*10n**18n+BigInt(b.padEnd(18,'0'));};
  const total=units(common.quantity),step=units(common.per_order_step);
  if(step<=0n||step>total)throw Error('INVALID_STEPWISE');
  const policy={mode:'DN_PRIVATE_INDEPENDENT_V1',total_target:common.quantity,per_order_step:common.per_order_step,maker_timeout_seconds:60};
  if(common.farm_mode==='points'){
   policy.pricing_rule='POINTS_V1';
  }else if(common.history_entry_pct!==undefined||common.history_exit_pct!==undefined){
   const entry=exitParameters(common.history_entry_pct),exit=exitParameters(common.history_exit_pct);
   if(!entry||!exit)throw Error('INVALID_TARGETS');
    Object.assign(policy,{entry_target_bps:entry.target_spread_bps,exit_target_bps:exit.target_spread_bps,wait_until_stopped:true});
  }else if(common.entry_pricing==='hedge'||common.entry_pricing==='near_taker'){
     const staged=common.entry_threshold_mode==='staged',buffer=staged?'0':common.buffer_bps;
     if(!/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(buffer)||!(Number(buffer)>=0&&Number(buffer)<10000))throw Error('INVALID_ENTRY_THRESHOLD');
     Object.assign(policy,{pricing_rule:'HEDGE_BOUND_V1',buffer_bps:buffer});
    if(staged)policy.staged_entry=true;
   if(common.entry_pricing==='near_taker')policy.maker_placement='near_taker';
  }
  if(common.leverage!==undefined){
   if(!/^[1-9]\d*$/.test(common.leverage)||!Number.isSafeInteger(Number(common.leverage)))throw Error('INVALID_STEPWISE');
   policy.leverage=Number(common.leverage);
  }
  // No fee observation or cost approval is requested for new operations.
 const sizing=common.notional_usd===undefined?{}:{sizing_usd:{
  notional_usd:shiftDecimal(common.notional_usd.trim(),0),order_notional_usd:shiftDecimal(common.order_notional_usd.trim(),0)
 }};
 return {version:2,legs,...sizing,intent:{id:common.id,quantity:common.quantity,side:common.side,stepwise:policy},lifetime:Number(common.lifetime),poll_seconds:Number(common.poll_seconds)};
}
function createAndLaunch(client){
 let pending=false;
 return async function start(config,{confirmed,current,onConfigured=()=>{},restartOf=null}){
  if(pending)return;
  if(!confirmed)throw Error('CONSENT_REQUIRED');
  if(!current())throw Error('STALE');
  pending=true;
  try{
   const row=await client.mutate('configure',restartOf?{config,restart_of:restartOf}:{config});
   if(!current())throw Error('STALE');
   const id=config.intent.id;
   if(!row.strategies?.some(s=>s.id===id))throw Error('strategy_mismatch');
   onConfigured(row);
   return await client.mutate('launch',{strategy_id:id,positions_flat_confirmed:true});
  }finally{pending=false;}
 };
}
function shiftDecimal(value,places){
 const match=/^([+-]?)(\d*)(?:[.,](\d*))?$/.exec(String(value));
 if(!match||!(match[2]||match[3]))return null;
 const [,sign,whole,fraction='']=match;
 const point=whole.length+places;
 const split=Math.max(0,point);
 const digits='0'.repeat(Math.max(0,-point))+(whole+fraction).padEnd(split,'0');
 const integer=digits.slice(0,split).replace(/^0+/,'')||'0';
 const decimals=digits.slice(split).replace(/0+$/,'');
 return (sign==='-'&&(integer!=='0'||decimals)?'-':'')+integer+(decimals?'.'+decimals:'');
}
function percentNumber(bps,maximumFractionDigits=4,signDisplay='auto'){
 return (Number(bps)/100).toLocaleString('ru-RU',{maximumFractionDigits,signDisplay});
}
function spreadPercent(bps){return percentNumber(bps)+'%';}
function previewDecimal(value){
 if(typeof value==='number')return Number.isFinite(value)?value:null;
 const text=String(value??'').trim().replace('−','-').replace(',','.');
 if(!/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/.test(text))return null;
 const parsed=Number(text);
 return Number.isFinite(parsed)?parsed:null;
}
function parseHistoryTarget(raw){
 const parsed=previewDecimal(raw);
 return parsed!==null&&parsed>-100&&parsed<100?parsed:null;
}
function spreadDollars(notional,entry){
 const volume=previewDecimal(notional),target=parseHistoryTarget(entry);
 return volume>0&&target!==null?previewDecimal(volume*target/100):null;
}
function bindSpreadTarget(slider,field,getAxis,pointerValue,onRelease){
 let drag=null;
 function write(value){
  const {min,max}=getAxis();
  field.value=String(Number(Math.max(min,-99.999999,Math.min(max,99.999999,value)).toFixed(6)));
  field.dispatchEvent(new Event('input',{bubbles:true}));
 }
 slider.addEventListener('keydown',event=>{
  const axis=getAxis(),selected=previewDecimal(field.value);
  if(!axis||selected===null)return;
  const step=(axis.max-axis.min)/50;
  const steps={ArrowUp:step,ArrowRight:step,ArrowDown:-step,ArrowLeft:-step,PageUp:step*10,PageDown:-step*10};
  if(event.key==='Home')write(axis.min);
  else if(event.key==='End')write(axis.max);
  else if(Object.hasOwn(steps,event.key))write(selected+steps[event.key]);
  else return;
  event.preventDefault();
 });
 slider.addEventListener('pointerdown',event=>{
  if(event.button!==0||drag||!getAxis())return;
  event.preventDefault();
  drag={id:event.pointerId,offset:pointerValue(event)-Number(field.value)};
  slider.setPointerCapture(event.pointerId);
  slider.setAttribute('data-dragging','');
 });
 slider.addEventListener('pointermove',event=>{
  if(getAxis()&&drag?.id===event.pointerId)write(pointerValue(event)-drag.offset);
 });
 slider.addEventListener('lostpointercapture',event=>{
  if(drag?.id!==event.pointerId)return;
  drag=null;
  slider.removeAttribute('data-dragging');
  onRelease();
 });
}
function entryPreviewEconomics(snapshot,{history_entry_pct,history_exit_pct,preview_funding_usd}={},assumedEntryPct=null){
 const threshold=previewDecimal(history_entry_pct),target=previewDecimal(history_exit_pct);
 const funding=previewDecimal(preview_funding_usd);
 const qty=Number(snapshot.quantity);
 const long=Object.fromEntries(Object.entries(snapshot.long).map(([k,v])=>[k,Number(v)]));
 const short=Object.fromEntries(Object.entries(snapshot.short).map(([k,v])=>[k,Number(v)]));
 const spread=(short.mid/long.mid-1)*100;
 const entry=(short.entry-long.entry)*qty;
 const current=entry+(long.close-short.close)*qty;
 // Anchor both scenarios to the current long price and relative book costs.
 const assumedShortEntry=assumedEntryPct===null?short.entry:long.mid*(1+assumedEntryPct/100)*short.entry/short.mid;
 const targetClose=target!=null&&target>-100?long.mid*(1+target/100)*short.close/short.mid:null;
 const scenario=targetClose==null?null:(assumedShortEntry-long.entry+long.close-targetClose)*qty;
 return {
  spread, meetsThreshold:threshold==null?null:short.mid>=long.mid*(1+threshold/100),
  executableSpread:(short.entry/long.entry-1)*100, entry, current,scenario,
   scenarioWithFunding:scenario!==null&&funding!==null?scenario+funding:null
 };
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
 const fromBps=v=>typeof v==='number'&&Number.isFinite(v)?percentNumber(v,7):'—';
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
  el('p','Taker all-in · 100k USD: текущий снимок и Медиана 7д, %. Фиксированные 10k / 100k / 1m не масштабируются линейно и не являются ценами реальных ордеров. Maker-пара стратегии — не эти taker-издержки.',c);
 const label=el('label','Фильтр актива или venue',c),filter=el('input',undefined,label);filter.type='search';filter.autocomplete='off';filter.setAttribute('aria-label','Фильтр издержек');
 const count=el('p','',c),holder=el('div',undefined,c);
 const markets=Array.isArray(cost.markets)?cost.markets:[];
 function costs(){
  holder.replaceChildren();const term=String(filter.value||'').trim().toLowerCase();
  const venueLabel=r=>[r.venue,r.listing?.builder_name,r.listing?.venue_symbol].filter(Boolean).join(' · ');
  const rows=markets.filter(r=>[r.asset,venueLabel(r)].some(v=>String(v||'').toLowerCase().includes(term)));
  count.textContent='Показаны '+Math.min(rows.length,30)+' из '+rows.length+' · всего получено '+markets.length;
   table(holder,['Актив','Venue','Рынок','100k сейчас · %','Медиана 7д · %','as_of'],rows.slice(0,30),r=>[r.asset,venueLabel(r),r.market_open===false?'Рынок закрыт':r.market_open===true?'Открыт':'—',fromBps(r.current_bps?.['100000']),fromBps(r.reference_bps?.['100000']),r.as_of||'—']);
 }
 filter.oninput=costs;costs();
 const f=source('FundingScreener',fund,'https://fund.thevsedefi.xyz/screener');
  el('p','Funding · годовое представление истории (APR), не прогноз. NOW и период — %/ч в указанном направлении; отрицательный NOW означает расход, не гарантированный carry. Usual 4д — усечённое историческое среднее.',f);
 const rows=Array.isArray(fund.rows)?fund.rows:[];
 function group(supported,title){
  const details=el('details',undefined,f);details.open=supported;el('summary',title,details);
  const all=rows.filter(r=>r.execution_supported===supported);
  el('p','Показаны '+Math.min(10,all.length)+' из '+all.length+' полученных · upstream всего '+num(fund.total_rows),details);
   table(details,['Актив','Шорт','Лонг','NOW · %/ч','Usual 4д · %/ч','Период 4д · %/ч','APR истории · %','Покрытие 7д','Удержание 4д'],all.slice(0,10),r=>[r.asset,r.short_venue,r.long_venue,fromBps(r.now_bps_hr),fromBps(r.usual_4d_bps_hr),fromBps(r.period_4d_bps_hr),num(r.apr_4d_pct),pct(r.coverage_7d),pct(r.held_4d)]);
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
 if(row.entry_cost_policy.version==='DN_PRIVATE_INDEPENDENT_V1')return 'Комиссии аккаунта не запрашиваются и недоступны до сделок. Вход — по направленному спреду, без фильтра покрытия расходов.';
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
function statusText(value,{running,policy}={}){
 if(value==='ENTRY_PAUSED')return 'Вход на паузе · час истёк, требуется ваше решение';
 if(value==='ENTRY_FINISHED')return 'Попытка завершена без позиции';
  if(running===false&&['RUNNING','WAITING'].includes(value))return 'Остановлена · исполнение заблокировано';
  if(value==='WAITING'&&pointsMode(policy))return 'Ожидает свежие стаканы и допустимую лимитку';
 return ({WAITING:'Ожидает благоприятный спред и допустимую цену лимитки',DONE:'Циклы завершены · обе ноги закрыты',NEW:'Готова к запуску',RUNNING:'Исполняется',UNKNOWN:'Результат неизвестен — нужна сверка',ATTENTION:'Требуется ручная сверка',COMPLETED_CONFIRMED:'Исполнено',CONFIGURED:'Настроена'})[value]||'Ожидает запуска';}
const hedgeStops={
 partial_hedge_below_minimum:'Объём вне шага или минимума встречного рынка.',
 hedge_residual_below_minimum:'Остаток вне шага или минимума встречного рынка.',
 hedge_residual_book_stale:'Для добора нет свежего стакана.',
 hedge_terminal_unverified:'Статус IOC не разрешает добор остатка.'
};
function hedgeNotice(s,running){
 if(!s?.intent?.stepwise||s.residual_base==null)return null;
 const last=s.journal?.at(-1)?.event;
 if(running&&['primary_read_retry','hedge_read_retry'].includes(last))return 'Нет ответа по заявке. После паузы бот проверит тот же ордер.';
 if(running&&last==='position_read_retry')return 'Нет ответа по позициям. Бот повторит проверку после паузы.';
 if(running&&last==='hedge_book_retry')return 'Есть незахеджированный объём. Бот ждёт свежий встречный стакан и перепроверит позиции перед заявкой.';
 if(running&&last==='hedge_positions_rechecking')return 'Позиции расходятся с подтверждёнными сделками. Бот повторяет сверку без новой заявки.';
 if(last==='hedge_positions_require_reconciliation')return 'Не удалось подтвердить объём по обеим позициям. Сверьте позиции и ручные сделки; новая заявка не отправлена.';
 const residual=String(s.residual_base).replace(/^-/,'');
 if(!/[1-9]/.test(residual.split(/[Ee]/)[0]))return null;
 let action;
 if(Object.hasOwn(hedgeStops,last)){
  action=`${hedgeStops[last]} Хедж остановлен.`;
 }else if(!running||s.status==='ATTENTION'||s.status==='UNKNOWN'){
  const reason=s.failure?` (${s.failure.stage}: ${s.failure.code})`:'';
  action=`Исполнение остановлено${reason}. Сверьте заявку и сделки.`;
 }else if(last==='hedge_reconciliation_pending'){
  action='Бот сверяет прежнюю IOC. Новая заявка не отправляется.';
 }else{
  action='Бот сверяет исполнения. Следующая лимитка ждёт полного хеджа.';
 }
 return `Остаток хеджа: ${residual}. ${action}`;
}
function entryDecisionLabels(state){
 if(state?.status!=='ENTRY_PAUSED'||!Number.isSafeInteger(state.entry_attempt))return {};
 return Number(state.hedge_filled)>0
  ?{continue:'Продолжить набор ещё на час',accept:'Оставить текущий объём'}
  :{continue:'Продолжить ожидание ещё на час',finish:'Завершить попытку'};
}
function stepwiseSummary(s){
 const policy=s.intent?.stepwise;if(!policy)return null;
 return 'Последовательный вход · общий объём '+policy.total_target+' · объём шага '+policy.per_order_step+' · '+statusText(s.status,{policy})+' · фаза '+s.phase;
}
function bindMarketPicker({input,button,list,status,selection,onChange}){
 let catalog=[],matches=[],active=-1;
 function close(){
  active=-1;
  list.hidden=true;
  list.replaceChildren();
  input.removeAttribute('aria-activedescendant');
  input.setAttribute('aria-expanded','false');
  input.value=selection.value;
  status.textContent='';
 }
 function show(query){
  if(input.disabled)return;
  active=-1;
  matches=filterMarketRows(catalog,query);
  const options=matches.map((row,index)=>{
   const option=list.ownerDocument.createElement('div');
   option.id=`${list.id}-${index}`;
   option.dataset.index=String(index);
   option.dataset.symbol=row.symbol;
   option.setAttribute('role','option');
   option.setAttribute('aria-selected',String(row.symbol===selection.value));
   option.setAttribute('aria-disabled',String(!row.supported));
   const label=row.label&&row.label!==row.symbol?`${row.symbol} · ${row.label}`:row.symbol;
   option.textContent=row.supported?label:`${label} — ${row.reason||'не поддерживается'}`;
   return option;
  });
  list.replaceChildren(...options);
  list.hidden=false;
  input.removeAttribute('aria-activedescendant');
  input.setAttribute('aria-expanded','true');
  status.textContent=matches.length?`Найдено: ${matches.length}`:'Ничего не найдено. Измените запрос.';
 }
 function choose(index){
  const row=matches[index];
  if(!row?.supported||list.hidden||input.disabled)return;
  const changed=selection.value!==row.symbol;
  selection.value=row.symbol;
  close();
  if(changed)onChange();
 }
 input.addEventListener('click',()=>{if(list.hidden){show('');input.select();}});
 button.addEventListener('mousedown',event=>event.preventDefault());
 button.addEventListener('click',()=>{
  input.focus();
  if(selection.value)input.select();
  show(selection.value?'':input.value);
 });
 input.addEventListener('input',()=>{
  if(selection.value){selection.value='';onChange();}
  show(input.value);
 });
 input.addEventListener('blur',close);
 list.addEventListener('mousedown',event=>event.preventDefault());
 list.addEventListener('click',event=>{
  const option=event.target.closest('[role=option]');
  if(option)choose(Number(option.dataset.index));
 });
 input.addEventListener('keydown',event=>{
  if(event.isComposing)return;
  const key=event.key;
  if(key==='Escape'&&!list.hidden){
   event.preventDefault();event.stopPropagation();close();
  }else if(key==='Enter'){
   event.preventDefault();
   if(list.hidden)show('');else choose(active);
  }else if(key==='ArrowDown'||key==='ArrowUp'){
   event.preventDefault();
   if(list.hidden)show('');
   const step=key==='ArrowDown'?1:-1;
   const start=active<0&&step<0?matches.length:active;
   for(let i=start+step;i>=0&&i<matches.length;i+=step){
    if(!matches[i].supported)continue;
    if(active>=0)list.children[active].classList.remove('active');
    active=i;
    const option=list.children[i];
    option.classList.add('active');
    input.setAttribute('aria-activedescendant',option.id);
    option.scrollIntoView({block:'nearest'});
    break;
   }
  }
 });
 return {close,setCatalog(rows,symbol=''){
  catalog=rows;
  selection.value=rows.some(row=>row.supported&&row.symbol===symbol)?symbol:'';
  input.disabled=button.disabled=!rows.length;
  close();
 }};
}
function strategyName(id){const name=String(id||'').replace(/-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i,'');return !name||name==='dn'?'Ручная стратегия':name;}
function eventText(value){return ({hedge_refreshed_after_fill:'Цена встречной IOC обновлена по свежему стакану для подтверждённого остатка',farming_created:'Созданы ограниченные автоматические циклы',opening_turnover_reserved:'Учтён лимит оборота открытия',both_legs_hedged_hold_started:'Обе ноги подтверждены; начался отсчёт удержания',write_ahead_close_primary:'Подготовлено reduce-only закрытие первой ноги',write_ahead_close_hedge:'Подготовлено reduce-only закрытие второй ноги',close_primary_ack_not_fill:'Ответ на закрытие первой ноги — это ещё не сделка',close_hedge_ack_not_fill:'Ответ на закрытие второй ноги — это ещё не сделка',close_primary_confirmed_trades:'Подтверждены сделки закрытия первой ноги',close_hedge_confirmed_trades:'Подтверждены сделки закрытия второй ноги',both_legs_confirmed_flat_done:'Обе ноги закрыты; циклы завершены',flat_random_delay_persisted:'Обе ноги закрыты; сохранена задержка перед следующим циклом',next_bounded_cycle:'Начат следующий ограниченный цикл',farming_requires_attention:'Циклы остановлены; нужна ручная сверка позиций и заявок',created:'Стратегия сохранена',reconciled_flat_baseline:'Проверены позиции и открытые заявки',reconciled_before_hedge:'Первый объём подтверждён; проверена вторая биржа',write_ahead_primary:'Подготовлена заявка на первой бирже',write_ahead_hedge:'Подготовлена встречная заявка на второй бирже',primary_ack_not_fill:'Первая биржа ответила на заявку — это ещё не сделка',hedge_ack_not_fill:'Вторая биржа ответила на заявку — это ещё не сделка',primary_confirmed_trades:'Подтверждены сделки на первой бирже',hedge_confirmed_trades:'Подтверждены сделки на второй бирже',unknown_primary:'Результат первой заявки неизвестен; повтор запрещён',unknown_hedge:'Результат второй заявки неизвестен; повтор запрещён',failure_requires_attention:'Исполнение остановлено: нужна ручная сверка',completed_confirmed_positions_remain_open:'Обе ноги исполнены; позиции остаются открытыми'})[value]||'Состояние обновлено';}
if(typeof module!=='undefined'&&module.exports)module.exports={fundingReasons,bookSourceText,bindMarketPicker,createAndLaunch,createLaunchFlow,createEntrySourcePanel,renderEntrySources,entrySourceNumber,entrySourceURL,filterMarketRows,validateConnection,configErrorText,createMarketLoader,createClient,serializeSetupSecret,serializeLeg,logoutAndRefresh,buildSimpleConfig,buildFarmingPolicy,entryCostText,statusText,eventText,strategyName,stepwiseSummary,hedgeNotice,entryDecisionLabels,shiftDecimal,closedDollarResult,entryPreviewEconomics,targetExitProgress};
function portfolioPlot(data,days){
 const end=data.at,cutoff=end-days*86400;
 const points=data.history.filter(([at])=>at>=cutoff&&Math.floor(at)<Math.floor(end));
 points.push([end,data.scope,data.complete?data.total:null]);
 const valid=points.filter(p=>p[2]!=null);
 if(valid.length<2)return null;
 const start=points[0][0];
 const values=valid.map(p=>Number(p[2]));
 const min=Math.min(...values),max=Math.max(...values),mid=(min+max)/2;
 // Keep rounding and small stablecoin moves from filling the entire plot.
 const halfRange=Math.max((max-min)*.55,Math.abs(mid)*.01,.01);
 const low=mid-halfRange,high=mid+halfRange;
 let path='',previous=null;
 for(const point of points){
  const [at,scope,value]=point;
  if(value==null){previous=null;continue;}
  const x=900*(at-start)/(end-start),y=110*(high-Number(value))/(high-low);
  const join=previous&&scope===previous[1]&&at-previous[0]<=600;
  path+=`${join?'L':'M'}${x.toFixed(2)} ${y.toFixed(2)}${join?' ':' h0.1 '}`;
  previous=point;
 }
 const full=start-cutoff<=300;
 const first=full?(data.history.find(([at])=>at>=cutoff-300&&at<=cutoff)??points[0]):points[0];
 const comparable=data.complete&&first[2]!=null&&first[1]===data.scope&&points.every(p=>p[1]===data.scope&&p[2]!=null);
 return {start,end,low,high,path,full,delta:comparable?Number(data.total)-Number(first[2]):null};
}
if(typeof module!=='undefined'&&module.exports)Object.assign(module.exports,{spreadDollars,bindSpreadTarget,portfolioPlot});
if(typeof document==='undefined')return;
const $=id=>document.getElementById(id);
const sensitive=()=>document.querySelectorAll('input[type=password]');
function clearSecrets(){sensitive().forEach(el=>{el.value='';});}
let timer=null,uiEpoch=0,connectionTarget=null;
const connectionVersion=[0,0];
function editConnection(n){connectionVersion[n]++;}
let vaultReadiness=[],migrationVersion=0,unlockIdentity=null,memoryCustody=false;
function closeMigration(){migrationVersion++;unlockIdentity=null;const f=$('runtime-unlock');delete f.dataset.pending;f.querySelector('button[type=submit]').disabled=false;$('connection-migration-modal').close();f.reset();$('runtime-status').textContent='';}
function needsMigration(){return !memoryCustody&&savedConnections.every(Boolean)&&vaultReadiness.length===2&&vaultReadiness.some(v=>v?.automatic_ready===false);}
function openMemoryUnlock(identity){
 closeMigration();
 unlockIdentity=identity;
 const form=$('runtime-unlock'),password=form.elements.primary_passphrase,other=form.elements.hedge_passphrase;
 $('migration-title').textContent='Разблокировать '+connectionLabel(identity);
 form.querySelector('p').textContent='Пароль остаётся в памяти до перезапуска сервиса. Разблокировка не запускает торговлю.';
 password.parentElement.firstChild.textContent='Пароль шифрования ключа';
 other.disabled=true;other.parentElement.hidden=true;
 form.querySelector('button[type=submit]').textContent='Разблокировать';
 $('connection-migration-modal').showModal();password.focus();
}
function openMigration(){if(!client.authenticated||!needsMigration())return;closeMigration();$('connection-migration-modal').showModal();$('runtime-unlock').elements.primary_passphrase.focus();}
 let savedConnections=[null,null],connectionModalVersion=0,connectionSlot=0,connectionsKnown=false;
 let editedConnection=null,deletingConnection=false;
 const connectionStatus=document.createElement('p');
 connectionStatus.setAttribute('role','status');
 $('connection-list').after(connectionStatus);
 function closeConnection(){
  connectionModalVersion++;closeHelp();editedConnection=null;
 $('connection-modal').close();
 for(let n=0;n<2;n++){
  $('leg-'+n).querySelectorAll('input').forEach(el=>{el.value='';});
  editConnection(n);connectionInfo(n);
 }
 $('connection-message').textContent='';
}
function chooseConnectionSlot(n){
 connectionSlot=n;
 for(let i=0;i<2;i++)$('leg-'+i).hidden=i!==n;
 $('connection-slot').value=String(n);
}
 function openConnection(n=null,field=null,identity=null){
 if(!connectionsKnown)return false;
 if(n===null)n=0;
  editedConnection=identity;
  connectionModalVersion++;$('connection-message').textContent='';chooseConnectionSlot(n);
 $('connection-slot').parentElement.hidden=true;
 $('leg-'+n).querySelector('legend').textContent='Торговый аккаунт';
  $('leg-'+n).querySelectorAll('input').forEach(el=>{el.value='';});
  const heading=$('connection-modal').querySelector('h2');
  heading.textContent=identity?'Редактировать подключение':'Создать подключение';
  $('setup-'+n).querySelector('button').textContent=identity?'Сохранить изменения':'Сохранить подключение и зашифровать ключ';
  if(identity){
   const venue=$('connection-deployment-'+n),box=$('leg-'+n);
   venue.value=identity.deployment;venue.dispatchEvent(new Event('change'));
   box.querySelector('[name=account]').value=identity.account;
   box.querySelector('[name=api_key_index]').value=identity.api_key_index??'';
   $('connection-message').textContent='Введи торговый ключ и пароль шифрования для обновлённого подключения.';
  }
 connectionInfo(n);
 $('connection-modal').showModal();
 const target=field==='signer'?$('setup-'+n).querySelector('button'):field?$('leg-'+n).querySelector('[name='+field+']'):$('connection-deployment-'+n);
 target?.focus();return true;
}
 function sameConnection(a,b){
  return Boolean(a&&b&&a.deployment===b.deployment&&a.account===b.account&&a.signer===b.signer&&a.api_key_index===b.api_key_index);
 }
 function connectionLabel(identity){
  const venue=venues.find(v=>v[0]===identity.deployment)?.[1]||identity.deployment;
  const slot=identity.api_key_index==null?'':` · слот ${identity.api_key_index}`;
  return `${venue} · ${identity.account}${slot} · …${identity.signer.slice(-8)}`;
 }
 async function deleteConnection(identity){
  if(deletingConnection||!window.confirm(`Удалить подключение ${connectionLabel(identity)} из бота?`))return;
  deletingConnection=true;
  const epoch=uiEpoch;
  connectionStatus.textContent='Удаление…';
  try{
   const row=await client.mutate('delete-connection',{identity,confirmed:true});
   deletingConnection=false;
   if(epoch===uiEpoch){render(row);connectionStatus.textContent='Подключение удалено.';}
  }catch(error){
   if(epoch===uiEpoch&&error.message!=='STALE')connectionStatus.textContent=liveErrorText(error);
  }finally{deletingConnection=false;}
 }
 function renderConnections(identities,known=true,catalog=identities.filter(Boolean),{running=false,used=[],locked=[]}={}){
  if(!known)connectionStatus.textContent='';
 connectionsKnown=known;
 savedConnections=[identities?.[0]||null,identities?.[1]||null];
 const out=$('connection-list');out.replaceChildren();
 catalog.forEach(identity=>{
  if(!identity)return;
  const card=document.createElement('article');card.className='connection-card';
  const title=document.createElement('h2');title.textContent=venues.find(v=>v[0]===identity.deployment)?.[1]||identity.deployment;
  const account=document.createElement('p');account.textContent=(identity.deployment.startsWith('lighter-')?'Account Index: ':'Аккаунт: ')+identity.account;
   const status=document.createElement('p');status.className='connection-saved';
   status.textContent=`${identity.api_key_index==null?'':'Слот '+identity.api_key_index+' · '}Ключ …${identity.signer.slice(-8)}`;
   const actions=document.createElement('div');actions.className='actions';
   const edit=cardText(actions,'button','Редактировать','secondary');
   const remove=cardText(actions,'button','Удалить','secondary');
   const inUse=used.some(leg=>sameConnection(leg,identity));
   edit.disabled=remove.disabled=running||inUse||deletingConnection;
   edit.addEventListener('click',()=>openConnection(null,null,identity));
   remove.addEventListener('click',()=>deleteConnection(identity));
   if(locked.some(item=>sameConnection(item,identity))){
    const unlock=cardText(actions,'button','Разблокировать','secondary');
    unlock.addEventListener('click',()=>openMemoryUnlock(identity));
   }
    card.append(title,account,status,actions);
    if(identity.deployment==='evedex-arbitrum-one'){
     const positions=cardText(actions,'button','Показать позиции','secondary');
     positions.addEventListener('click',async()=>{
      const version=++positionRequest;
      connectionStatus.textContent='Запрашиваю позиции EVEDEX…';
      try{
       const row=await client.mutate('connection-positions',{identity});
       if(version===positionRequest&&client.authenticated)connectionStatus.textContent=`EVEDEX · ${identity.account}: `+
        (row.positions.map(p=>`${p.symbol}: ${p.quantity}`).join('; ')||'открытых позиций нет');
      }catch(error){if(version===positionRequest&&client.authenticated)connectionStatus.textContent='Не удалось получить позиции EVEDEX.';}
     });
    }
   if(inUse)cardText(card,'small','Используется сохранённой стратегией.');
   out.append(card);
 });
 if(!catalog.length)out.textContent='Подключений пока нет. Создайте первое, чтобы настроить аккаунт и зашифровать торговый ключ.';
 $('migrate-connections').hidden=!needsMigration();$('create-connection').disabled=!known;
 $('connection-capacity').textContent='Сохраните торговые аккаунты, затем выберите два подключения в стратегии.';
 for(let n=0;n<2;n++){
  const select=$(n?'hedge-deployment':'primary-deployment'),signature=JSON.stringify(catalog);
  if(select.dataset.catalog===signature)continue;
   const previous=select.selectedOptions[0]?.identity;
   const editing=$('strategy-modal').open;
  select.replaceChildren();
  for(const identity of catalog){
    const option=new Option(connectionLabel(identity),identity.deployment);
   option.identity=identity;select.append(option);
  }
   const preferred=editing?previous:previous||identities[n];
   const match=catalog.findIndex(i=>sameConnection(i,preferred));
   select.selectedIndex=match>=0||editing?match:Math.min(n,catalog.length-1);
   if(!editing&&n===1&&select.value===$('primary-deployment').value){
   const other=catalog.findIndex(identity=>identity.deployment!==select.value);
   if(other>=0)select.selectedIndex=other;
  }
  select.dataset.catalog=signature;
   if(!sameConnection(previous,select.selectedOptions[0]?.identity))select.dispatchEvent(new Event('change'));
 }
}
$('migrate-connections').addEventListener('click',openMigration);
$('cancel-migration').addEventListener('click',closeMigration);
$('connection-migration-modal').addEventListener('cancel',e=>{e.preventDefault();closeMigration();});
$('create-connection').addEventListener('click',()=>openConnection());
$('cancel-connection').addEventListener('click',closeConnection);
$('connection-modal').addEventListener('cancel',event=>{event.preventDefault();closeConnection();});
$('connection-slot').addEventListener('change',()=>{connectionModalVersion++;clearSecrets();chooseConnectionSlot(Number($('connection-slot').value));$('connection-message').textContent='';});

function gate(auth){
 if(!auth){resetPortfolio();pointsCosts.clear();}
 else if(!$('portfolio').hidden)showPortfolioPanel(portfolioPanel);
 if(!auth){monitoredId=null;acknowledgedFunding.clear();syncPositionBooks(null);resetTradeHistory();}
 uiEpoch++;clearSecrets();$('message').textContent='';$('login-panel').hidden=auth;$('workspace').hidden=!auth;$('logout').hidden=!auth;
 clearTimeout(timer);
 if(!auth){
  convergenceVersion++;convergenceAccounts=[];convergenceDraft=null;
  $('convergence-summary').hidden=true;$('convergence-summary').textContent='';
  delete $('convergence-summary').dataset.signature;
  targetFields.account.replaceChildren();
 }
 if(!auth){vaultReadiness=[];closeMigration();savedConnections=[null,null];closeConnection();renderConnections([],false);entrySourcePanel.reset();$('entry-sources').open=false;closeHelp();stream.reset();connectionTarget=null;$('config-message').textContent='';$('config-connections').hidden=true;$('strategy-modal').close();$('strategy-list').replaceChildren();cardsSignature='';launchFlow.update({});deleteFlow.update({});exitFlow.update({});launchFlow.reset();deleteFlow.reset();exitFlow.reset();$('strategies').hidden=false;invalidate(true);$('runtime-status').textContent='';$('entry-cost-status').textContent='';$('vault-state').textContent='';for(let n=0;n<2;n++){$('market-search-'+n).value='';$('market-search-status-'+n).textContent='';$('market-state-'+n).textContent='';}$('ledger').replaceChildren();$('raw-state').textContent='';$('accounts').replaceChildren();$('summary').textContent='Исполнение заблокировано';$('message').textContent='';}
}
const client=createClient({onAuth:gate});
const entrySourcePanel=createEntrySourcePanel({client,doc:document,host:$('entry-sources-host'),status:$('entry-sources-status'),button:$('refresh-entry-sources')});
const launchFlow=createLaunchFlow({client,dialog:$('launch-modal'),checkbox:$('positions-flat'),submit:$('confirm-launch'),message:$('launch-message'),link:$('launch-connections'),cancel:$('cancel-launch'),onResult:render});
const deleteFlow=createLaunchFlow({client,dialog:$('delete-modal'),submit:$('confirm-delete'),message:$('delete-message'),cancel:$('cancel-delete'),action:'delete-strategy',onResult:render});
const exitTarget=$('exit-target'),exitDialog=$('exit-modal');
const legacyMinimum=$('exit-legacy-minimum'),legacyScope=$('exit-legacy-scope');
const exitFlow=createLaunchFlow({
 client,dialog:exitDialog,submit:$('confirm-exit'),message:$('exit-message'),cancel:$('cancel-exit'),
 action:'launch-exit',onResult:render,exitTarget,legacyMinimum,legacyScope,
 onOpen(state,nativeMarket){
  const {intent,exit}=state;
  exitDialog.dataset.strategy=intent.id;
  exitTarget.value=shiftDecimal(exit?.exit_target_bps??intent.stepwise.exit_target_bps??'0',-2);
  const points=pointsMode(intent.stepwise);
  $('exit-options').hidden=nativeMarket||points||Boolean(exit);
  $('exit-legacy-options').hidden=!exit?.legacy_exit_unbound;
  legacyMinimum.value='';legacyScope.value='';
  $('exit-title').textContent=nativeMarket?'Закрыть пару по рынку':exit?'Продолжить закрытие':'Выйти из стратегии';
  const quantities=`Объём на каждой ноге: ${state.accepted_quantity??intent.quantity} · шаг не более ${intent.stepwise.per_order_step}.`;
  $('exit-inventory').textContent=exit?`${quantities} Уже закрыто: ${exit.primary_filled} / ${exit.hedge_filled}.`:quantities;
  $('exit-threshold').textContent=nativeMarket?'Сначала EVEDEX закрывает объём стратегии по рынку без лимита цены. После подтверждённых сделок бот закрывает тот же объём на второй бирже. Цель спреда не применяется.':points?'Без ожидания спреда: лимитка на первой бирже, закрытие исполненного объёма по рынку на второй.':exit?.legacy_exit_unbound?'Укажите исходные параметры команды. Биржевые заявки разрешены только при совпадении с сохранёнными разрешениями.':exitThresholdText(exitParameters(exitTarget.value,exit));
  $('exit-maker-note').hidden=nativeMarket;
  $('exit-estimate').textContent='Оценка по стаканам появится при наличии свежих цен.';
  paintPositionQuote();
 }
});
exitTarget.addEventListener('input',()=>{$('exit-threshold').textContent=exitThresholdText(exitParameters(exitTarget.value));});
$('launch-form').addEventListener('submit',event=>{event.preventDefault();launchFlow.submit();});
$('delete-form').addEventListener('submit',event=>{event.preventDefault();deleteFlow.submit();});
$('exit-form').addEventListener('submit',event=>{event.preventDefault();exitFlow.submit();});
$('launch-connections').addEventListener('click',event=>{event.preventDefault();launchFlow.reset();openTab('connections');if(needsMigration())openMigration();else if(!memoryCustody)openConnection();});
$('refresh-entry-sources').addEventListener('click',()=>entrySourcePanel.refresh());
let positionRequest=0;
const venues=[['hyperliquid-mainnet-native','Hyperliquid · native'],['lighter-core-mainnet','Lighter · Core'],['lighter-rh-mainnet','Lighter · RH'],['entropy-mainnet-io','Entropy · io'],['aster-mainnet','Aster · Futures V3'],['extended-mainnet-starknet','Extended · Starknet'],['evedex-arbitrum-one','EVEDEX · Arbitrum One'],['binance-usdm-mainnet','Binance · USDⓈ-M (USDT)'],['bybit-linear-mainnet','Bybit · USDT Perpetual']];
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
const queuedPairs=[];
let createPending=false, draftId=null, draftGeneration=0, observedCaps=[];
let editSource=null, saveSettingsOnly=false;
const submitCreated=createAndLaunch(client);
function updateCreateButton(){
 if($('config').elements.farm_mode.value==='convergence'){updateConvergenceForm();return;}
 const selected=[0,1].every(n=>marketRows[n].some(m=>m.supported&&m.symbol===$('pair-select-'+n).value));
 const hasQueue=$('config').elements.exit_mode.value==='cycles'&&queuedPairs.length>0;
 $('save-config').disabled=createPending||(!selected&&!hasQueue)||(!saveSettingsOnly&&!$('create-flat-confirmed')?.checked)
  ||!previewDollars('notional_usd')||!previewDollars('order_notional_usd')
  ||!targetsReady();
}
function invalidate(markets=false){
  marketGeneration++;quoteData=null;$('quote-status').textContent='Пара ещё не проверена.';
  $('entry-sizing-status').hidden=true;
  renderEntryPreview();
  if(markets){
   marketLoader.reset();
   for(let n=0;n<2;n++){
    setLegMarkets(n,{status:'idle',rows:[]});
    stream.select(n,'',null);
   }
  }
 updateCreateButton();
}
 const deploymentPair=()=>({primary:$('primary-deployment').value,hedge:$('hedge-deployment').value});
 const priceStates=[{status:'idle'},{status:'idle'}];
 let historyKey='',historyRequest=null,targetPairKey='';
 let spreadCostPct=null;
 let historyDays=Number(document.querySelector('[data-history-days][aria-pressed="true"]').dataset.historyDays);
 const manualTargets=new Set();
 function targetsReady(){return targetFields.farm_mode.value==='points'||graphTargets.every(([,field])=>parseHistoryTarget(field.value)!==null);}
 let historyPoints=[],graphAxis=null,currentPairSpread=null,lastPairSpread=null;
 const spreadPlot=$('pair-history-plot');
 const targetFields=$('config').elements;
 const graphTargets=[
   [$('pair-spread-slider'),targetFields.history_entry_pct],
   [$('pair-exit-slider'),targetFields.history_exit_pct]
 ];
 const plotTop=12,plotBottom=148;
 function renderPrice(n,state){const el=$('price-preview-'+n);el.textContent=root.FundingPrices.compactPriceText(state);el.classList.toggle('price-error',state.status==='error'||(state.status==='ready'&&el.textContent.includes('—')));}
 const stream=root.FundingPrices.createPriceStream({client,onChange(n,state){priceStates[n]=state;renderPrice(n,state);renderCurrentPairSpread();}});
 function renderCurrentPairSpread(){
   const now=Date.now(),[first,second]=priceStates.map(state=>state.status==='ready'?state.data:null);
   const [long,short]=$('config').elements.side.value==='buy'?[first,second]:[second,first];
   const bothRecent=long&&short&&now-Math.min(long.observed,short.observed)<=15000;
   const indicative=bothRecent?((short.bid+short.ask)/(long.bid+long.ask)-1)*100:null;
   let spread=null;
   if(bothRecent&&Math.abs(long.observed-short.observed)<=3000){
     spread=indicative;
   }else if(quoteData?.round_trip?.status==='ready'&&now-quoteData.round_trip.observed_at*1000<=15000){
     const {long,short}=quoteData.round_trip;
     spread=(Number(short.mid)/Number(long.mid)-1)*100;
   }
   const previous=lastPairSpread;
   lastPairSpread=spread??previous??indicative;
   const displayed=spread??indicative??lastPairSpread;
   const text=displayed===null?'—':(spread===null&&indicative!==null?'≈ ':'')+spreadPercent(displayed*100);
   const note=spread!==null||displayed===null?'':indicative!==null?'· котировки разного времени':'· последнее значение';
   const value=$('pair-spread-current');
   const freshness=$('pair-spread-freshness');
   if(value.textContent!==text)value.textContent=text;
   if(freshness.textContent!==note)freshness.textContent=note;
   if(currentPairSpread!==spread||lastPairSpread!==previous){
     currentPairSpread=spread;
     paintGraphSpread();
   }
 }
 function plotY(value){
   return plotBottom-(value-graphAxis.min)/(graphAxis.max-graphAxis.min)*(plotBottom-plotTop);
 }
 function renderPairHistory(points,typical){
   const start=points[0][0],end=points.at(-1)[0];
   const values=[0,...points.map(point=>point[1]),...graphTargets.map(([,field])=>parseHistoryTarget(field.value)),currentPairSpread];
   const low=Math.min(...values),high=Math.max(...values);
   const padding=Math.max((high-low)*0.08,0.001);
   const min=low-padding,max=high+padding;
   graphAxis={min,max,typical};
   const x=time=>end===start?352:88+(time-start)/(end-start)*548;
   const line=points.map(([time,value],i)=>{
     const left=x(time).toFixed(2),top=plotY(value).toFixed(2);
     if(i>0&&time-points[i-1][0]===900)return `L${left},${top}`;
     return `M${left},${top}h0.1`;
   }).join(' ');
   $('pair-history-line').setAttribute('d',line);
   $('pair-history-zero').setAttribute('d',`M88,${plotY(0)}H636`);
   $('pair-history-median').setAttribute('d',`M88,${plotY(typical)}H636`);
   $('pair-history-max').textContent=spreadPercent(max*100);
   $('pair-history-min').textContent=spreadPercent(min*100);
   const date=new Intl.DateTimeFormat('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',timeZone:'UTC'});
   $('history-start').textContent=date.format(start*1000);
   $('history-mid').textContent=end>start?date.format((start+end)*500):'';
   $('history-end').textContent=end>start?date.format(end*1000):'';
   $('pair-spread-median').textContent=spreadPercent(typical*100);
   $('pair-spread-median-stat').hidden=false;
   $('pair-history-chart').hidden=false;
 }
 function paintGraphSpread(){
   const currentMarker=$('pair-history-current-marker');
   const levels=[...graphTargets.map(([,field])=>parseHistoryTarget(field.value)),currentPairSpread].filter(v=>v!==null);
   if(graphAxis&&!spreadPlot.querySelector('[data-dragging]')&&
     levels.some(v=>v<graphAxis.min||v>graphAxis.max)){
     renderPairHistory(historyPoints,graphAxis.typical);
   }
   for(const [slider,field] of graphTargets){
     const selected=parseHistoryTarget(field.value);
     slider.toggleAttribute('hidden',!graphAxis||selected===null);
     if(!graphAxis||selected===null)continue;
     slider.setAttribute('transform',`translate(0 ${plotY(selected)})`);
     slider.setAttribute('aria-valuemin',Math.max(-99.999999,graphAxis.min));
     slider.setAttribute('aria-valuemax',Math.min(99.999999,graphAxis.max));
     slider.setAttribute('aria-valuenow',selected);
     slider.setAttribute('aria-valuetext',spreadPercent(selected*100));
   }
   const showCurrent=graphAxis!==null&&currentPairSpread!==null
     &&currentPairSpread>=graphAxis.min&&currentPairSpread<=graphAxis.max;
   currentMarker.toggleAttribute('hidden',!showCurrent);
   if(showCurrent)currentMarker.setAttribute('transform',`translate(0 ${plotY(currentPairSpread)})`);
   renderGraphEstimate();
 }
 function pointerSpread(event){
   const y=new DOMPoint(event.clientX,event.clientY).matrixTransform(spreadPlot.getScreenCTM().inverse()).y;
   return graphAxis.min+(plotBottom-y)/(plotBottom-plotTop)*(graphAxis.max-graphAxis.min);
 }
 for(const [slider,field] of graphTargets){
   bindSpreadTarget(slider,field,()=>graphAxis,pointerSpread,paintGraphSpread);
 }
 const periods=document.querySelectorAll('[data-history-days]');
 periods.forEach(button=>button.addEventListener('click',()=>{
   historyDays=Number(button.dataset.historyDays);
   periods.forEach(item=>item.setAttribute('aria-pressed',String(item===button)));
   refreshPairHistory();
 }));
 function historyPair(){
   return {...deploymentPair(),primary_symbol:$('pair-select-0').value,hedge_symbol:$('pair-select-1').value,
     side:$('config').elements.side.value};
 }
 $('retry-pair-history').addEventListener('click',()=>refreshPairHistory(true));
 async function refreshPairHistory(retry=false){
   const pair=historyPair();
   const visible=targetFields.farm_mode.value==='funding'&&client.authenticated&&$('strategy-modal').open&&pair.primary!==pair.hedge&&Object.values(pair).every(Boolean);
   const accounts=connectionSelects.map(select=>select.selectedOptions[0]?.identity?.account);
   const pairKey=JSON.stringify([pair,accounts]);
   const key=visible?JSON.stringify([pairKey,historyDays]):'';
   if(!retry&&historyKey===key)return;
   historyKey=key;
   historyRequest?.abort();
   const status=$('pair-history-status'),chart=$('pair-history-chart');
   const retryButton=$('retry-pair-history');
   retryButton.hidden=true;
   $('pair-spread').hidden=!visible;
   if(visible){
     if(targetPairKey!==pairKey){
       if(targetPairKey)manualTargets.clear();
       spreadCostPct=null;
     }
     targetPairKey=pairKey;
   }
   const auto=manualTargets.size<graphTargets.length;
   for(const [,field] of graphTargets){
     if(!manualTargets.has(field)){field.value='';field.setCustomValidity('');}
   }
   updateCreateButton();
   historyPoints=[];graphAxis=null;currentPairSpread=null;lastPairSpread=null;
   chart.hidden=true;
   $('pair-spread-median-stat').hidden=true;
   paintGraphSpread();
   if(!visible){
     status.removeAttribute('data-loading');
     chart.removeAttribute('aria-busy');
     return;
   }
   const [entry,exit]=graphTargets.map(([,field])=>parseHistoryTarget(field.value));
   renderCurrentPairSpread();
   const request=new AbortController();
   historyRequest=request;
   status.setAttribute('data-loading','');
   chart.setAttribute('aria-busy','true');
   status.textContent='Загружаем свечи с двух бирж…';
   try{
     const {points,source,analysis,recommendation}=await client.spreadHistory({
       ...pair,period_days:historyDays,history_entry_pct:entry??0,history_exit_pct:exit??0,
       ...(auto&&accounts.every(Boolean)?{primary_account:accounts[0],hedge_account:accounts[1]}:{})
     },request.signal);
     if(request.signal.aborted)return;
     if(recommendation)spreadCostPct=Number(recommendation.fees_pct)+Number(recommendation.reserve_pct);
     if(auto&&recommendation?.status==='ready'){
       if(!manualTargets.has(targetFields.history_entry_pct))targetFields.history_entry_pct.value=recommendation.entry_pct;
       if(!manualTargets.has(targetFields.history_exit_pct))targetFields.history_exit_pct.value=recommendation.exit_pct;
       renderGraphEstimate();
       updateCreateButton();
     }
     if(points.length){
       status.textContent='Строим график спреда…';
       await new Promise(resolve=>setTimeout(resolve,0));
       if(request.signal.aborted)return;
       historyPoints=points;
       renderPairHistory(points,analysis.median_pct);
       paintGraphSpread();
     }else{
       historyPoints=[];graphAxis=null;chart.hidden=true;
       $('pair-spread-median-stat').hidden=true;
     }
     status.textContent=source==='unavailable'?'Не удалось загрузить свечи.':!points.length?'Нет совпадающих закрытых свечей.':
        source==='saved'?'Биржа не ответила. Показана сохранённая история.':
        recommendation?.status==='no_cycles'?'Нет повторявшихся входов и выходов.':
        recommendation?.status==='insufficient_history'?'Мало свежих свечей для подбора.':'';
     retryButton.hidden=source!=='unavailable'&&source!=='saved'&&points.length>0;
   }catch(error){
     if(!request.signal.aborted){
       status.textContent=error.message==='RATE_LIMITED'?'Лимит запросов. Повторите через минуту.':'Не удалось загрузить свечи.';
       retryButton.hidden=false;
     }
   }finally{
     if(!request.signal.aborted){
       status.removeAttribute('data-loading');
       chart.removeAttribute('aria-busy');
     }
   }
 }
const positionBooks=[null,null];
let positionState=null;
let monitoredId=null;
function monitoredStrategy(row){
 const cards=row?.strategies??[];
 const selected=cards.find(s=>(s.card_id??s.id)===monitoredId);
 return selected?.id??cards.find(s=>s.id===row?.state?.intent?.id)?.id??cards[0]?.id;
}
let lastPositionQuote=null,positionFunding=null,fundingScope=null,nextFundingRead=0;
const acknowledgedFunding=new Map();
async function refreshPositionFunding(row,id,closed){
 if(Date.now()<nextFundingRead)return;
 const scope=fundingScope;
 nextFundingRead=Date.now()+3600000;
 try{
  const data=await client.positionFunding(id);
  if(scope!==fundingScope||data.id!==id)return;
  positionFunding=data;
  if(closed)renderStrategies(row);
 }catch{if(scope===fundingScope)nextFundingRead=Date.now()+60000;}
}
const positionStream=root.FundingPrices.createPriceStream({client,depth:true,onChange(n,state){
 positionBooks[n]=state.data||null;
 paintPositionQuote();
}});
function syncPositionBooks(row){
 const id=monitoredStrategy(row);
 const s=row&&strategyRun(row,id).state,strategy=row?.strategies?.find(item=>item.id===id);
 const paired=s?.analytics&&['primary','hedge'].every(leg=>Number(s.analytics[leg]?.quantity)>0)
  &&Number(s.analytics.primary.quantity)===Number(s.analytics.hedge.quantity);
 const eligible=strategy&&paired&&['WAITING','RUNNING','ENTRY_PAUSED','COMPLETED_CONFIRMED'].includes(s.status)
  &&!s.farming&&!['ATTENTION','UNKNOWN','COMPLETED_CONFIRMED'].includes(s.exit?.status);
 const next=eligible?s:null;
 if(next?.intent.id!==positionState?.intent.id){
  positionState=null;lastPositionQuote=null;positionStream.reset();
  if(next)strategy.legs.forEach((leg,n)=>positionStream.select(n,leg.deployment,{...leg,symbol:leg.public_symbol??leg.symbol,supported:true}));
 }
 positionState=next;
 const closed=strategy&&s?.exit?.status==='COMPLETED_CONFIRMED';
 const held=next&&['ENTRY_PAUSED','COMPLETED_CONFIRMED'].includes(next.status);
 const scope=closed?`closed:${s.intent.id}`:next?JSON.stringify([next.intent.id,held,next.primary_filled,next.hedge_filled,
  next.exit?.primary_filled,next.exit?.hedge_filled]):null;
 if(scope!==fundingScope){fundingScope=scope;positionFunding=null;nextFundingRead=0;}
 positionStream.setVisible(!document.hidden&&!$('trade').hidden);
 positionStream.setActive(Boolean(next));
 if(scope&&!document.hidden&&!$('trade').hidden)refreshPositionFunding(row,s.intent.id,closed);
 paintPositionQuote();
}
function paintPositionQuote(){
  const target=$('position-quote'),s=positionState;
  if(!s||!target||target.dataset.strategy!==s.intent.id)return;
 const rate=s.funding_monitor?s.funding_monitor.current?.bps_hr:positionFunding?.bps_hr;
 $('position-funding').textContent=rate==null?'нет данных':percentNumber(rate,7,'exceptZero');
  const earned=$('position-earned-funding');
  if(earned)earned.textContent=positionFunding?.funding_usdc==null?'нет данных':dollars(Number(positionFunding.funding_usdc));
  const funding=positionFunding?.funding_usdc==null?null:Number(positionFunding.funding_usdc);
  const inventoryKey=JSON.stringify([s.intent.id,s.analytics,s.exit?.analytics,funding,s.funding_monitor?.paid_fees_known_usd,s.funding_monitor?.fees_complete]);
 let gross=0,unrealized=0,paidFees=0,allFeesKnown=true;
 const prices=[];
 for(const [n,leg] of ['primary','hedge'].entries()){
  const entry=s.analytics[leg],exit=s.exit?.analytics?.[leg];
  const qty=Number(entry.quantity),closed=Number(exit?.quantity||0),left=qty-closed;
  for(const a of closed?[entry,exit]:[entry]){
   const fees=Object.entries(a.fees_by_currency||{});
   if(!fees.length||fees.some(([currency])=>!['USD','USDC','USDT'].includes(currency)))allFeesKnown=false;
   else for(const [,fee] of fees)paidFees+=Number(fee);
  }
  const buy=(s.intent.side==='sell')===(n===0);
  const price=left===0?Number(entry.average_price):root.FundingPrices.closeVwap(positionBooks[n],buy,left);
  if(price==null)break;
  const direction=buy?-1:1;
  const openPnl=(price-Number(entry.average_price))*left*direction;
  unrealized+=openPnl;
  gross+=openPnl+closed*(Number(exit?.average_price||0)-Number(entry.average_price))*direction;
  prices.push(left===0?null:price);
 }
   const ready=prices.length===2;
   if(exitDialog.open&&exitDialog.dataset.strategy===s.intent.id){
    $('exit-estimate').textContent=ready
     ?`Если закрыть остаток сейчас по стаканам: ≈ ${dollars(gross,2)} за весь круг (до комиссий и фандинга).`
     :'Оценка по стаканам появится при наличии свежих цен.';
   }
  if(!ready&&lastPositionQuote?.key===inventoryKey){
   target.textContent=lastPositionQuote.amount;
   target.classList.add('stale-quote');
   target.title=`Последняя оценка · ${Math.max(0,Math.floor((Date.now()-lastPositionQuote.at)/1000))} с назад`;
   $('position-quote-note').textContent=target.title+' · '+lastPositionQuote.note;
   $('position-spread').textContent=lastPositionQuote.spread;
   $('position-upnl').textContent=lastPositionQuote.upnl;
   return;
  }
  target.classList.remove('stale-quote');
   if(s.funding_monitor){
    allFeesKnown=s.funding_monitor.fees_complete;
    paidFees=s.funding_monitor.paid_fees_known_usd==null?null:Number(s.funding_monitor.paid_fees_known_usd);
   }
   let estimate=gross;
   if(funding!=null)estimate+=funding;
   if(paidFees!=null)estimate-=paidFees;
   target.textContent=ready?'≈ '+dollars(estimate,2):'—';
   const feeNote=allFeesKnown?'уплаченные комиссии учтены, без будущих комиссий':paidFees==null?'комиссии неизвестны':'комиссии учтены частично';
   const fundingNote=funding==null?'фандинг не подтверждён':'начисленный фандинг учтён';
   target.title=ready?`По подтверждённым сделкам · ${feeNote} · ${fundingNote}`:'Ждём свежие стаканы с глубиной на остаток обеих ног';
   $('position-quote-note').textContent=target.title;
 const [longClose,shortClose]=s.intent.side==='buy'?prices:[prices[1],prices[0]];
 $('position-spread').textContent=ready&&longClose&&shortClose?spreadPercent((shortClose/longClose-1)*10000):'—';
  $('position-upnl').textContent=ready?dollars(unrealized,2):'—';
 if(ready)lastPositionQuote={key:inventoryKey,at:Math.min(...positionBooks.filter(Boolean).map(book=>book.observed),Date.now()),
  amount:target.textContent,note:target.title,spread:$('position-spread').textContent,upnl:$('position-upnl').textContent};
}
document.addEventListener('visibilitychange',()=>positionStream.setVisible(!document.hidden&&!$('trade').hidden));
setInterval(paintPositionQuote,1000);
 function syncPrice(n){const row=marketRows[n].find(r=>r.symbol===$('pair-select-'+n).value);stream.select(n,$(n?'hedge-deployment':'primary-deployment').value,row);refreshPairHistory();}
document.addEventListener('visibilitychange',()=>stream.setVisible(!document.hidden));
 $('strategy-modal').addEventListener('close',()=>{stream.setActive(false);refreshPairHistory();});
// Refresh age/staleness locally, without network reads or changing execution quotes.
 setInterval(()=>{if($('strategy-modal').open&&!document.hidden){priceStates.forEach((state,n)=>renderPrice(n,state));renderCurrentPairSpread();}},1000);
const marketStatus=['idle','idle'];
const pickers=[0,1].map(n=>bindMarketPicker({
 input:$('market-search-'+n),button:$('market-search-button-'+n),list:$('market-list-'+n),
 status:$('market-search-status-'+n),selection:$('pair-select-'+n),
 onChange:()=>{invalidate();syncPrice(n);}
}));
function setLegMarkets(n,{rows,status},symbol=''){
 marketRows[n]=rows;
 marketStatus[n]=status;
 pickers[n].setCatalog(rows,symbol);
 $('retry-markets-'+n).hidden=!['empty','error'].includes(status);
 $('market-state-'+n).textContent=({loading:'Загрузка инструментов…',empty:'Биржа вернула пустой список. Попробуйте ещё раз.',error:'Не удалось получить публичный список. Старые данные не используются.'})[status]||'';
}
const marketLoader=createMarketLoader({client,onChange(n,state){
 setLegMarkets(n,state);
 invalidate();stream.select(n,'',null);
 refreshPairHistory();
}});
const connectionSelects=[$('primary-deployment'),$('hedge-deployment')];
function loadLeg(n){return marketLoader.load(n,connectionSelects[n].value);}
let makerSide='buy';
function labelLegs(){
 const long=makerSide==='buy'?0:1,short=1-long;
 const points=targetFields.farm_mode.value==='points';
 $('leg-title-'+long).textContent='Лонг'+(points?(long===0?' · лимитка':' · рынок'):'');
 $('leg-title-'+short).textContent='Шорт'+(points?(short===0?' · лимитка':' · рынок'):'');
 const first=$('strategy-leg-'+(points?0:long)),second=$('strategy-leg-'+(points?1:short));
 if(first.nextElementSibling!==second)second.before(first);
 const side=$('config').elements.side;
 for(const [role,n] of [['buy',long],['sell',short]]){
  const deployment=connectionSelects[points?0:n].value;
  const name=venues.find(([key])=>key===deployment)?.[1]||deployment;
  const leg=role==='buy'?'Лонг':'Шорт';
   const execution=deployment==='evedex-arbitrum-one'?'лимитная · возможен taker':'post-only';
   side.querySelector(`[value="${role}"]`).textContent=[leg,name,execution].filter(Boolean).join(' · ');
 }
  $('extended-cap-note').hidden=!connectionSelects.some(el=>el.value==='extended-mainnet-starknet');
  const manualOnly=connectionSelects.some(el=>el.value==='evedex-arbitrum-one');
  $('evedex-note').hidden=!manualOnly;
  $('points-auto').disabled=!points||manualOnly;
  $('points-auto').hidden=!points||manualOnly;
  targetFields.exit_mode.options[0].textContent=manualOnly?'По моей команде: по рынку':'По моей команде';
  if(manualOnly&&targetFields.exit_mode.value==='cycles'){
   targetFields.exit_mode.value='manual';updatePointsSchedule();
  }
}
function changeMaker(){
 const side=$('config').elements.side.value;
 if(side===makerSide)return;
 if(targetFields.farm_mode.value==='points'){
  makerSide=side;labelLegs();invalidate();return;
 }
 // Underlying quote, config and stream slots are always maker first. Move
 // the entire route (including the account, not just its deployment).
 const routes=connectionSelects.map((el,n)=>({
  identity:el.selectedOptions[0]?.identity,rows:marketRows[n],status:marketStatus[n],symbol:$('pair-select-'+n).value
 })).reverse();
 makerSide=side;
 marketLoader.reset();
 for(const [n,route] of routes.entries()){
  const select=connectionSelects[n];
  select.selectedIndex=Array.from(select.options).findIndex(opt=>sameConnection(opt.identity,route.identity));
  setLegMarkets(n,route,route.symbol);
 }
 labelLegs();
 invalidate();
 for(const [n,route] of routes.entries()){
  if(route.status==='loading')loadLeg(n);
  else syncPrice(n);
 }
}
 const tabs=['trade','portfolio','connections','diagnostics'];
 function openTab(name){if($('connection-migration-modal').open)closeMigration();if($('connection-modal').open)closeConnection();clearSecrets();tabs.forEach(t=>{const active=t===name;$('tab-'+t).setAttribute('aria-selected',String(active));$('tab-'+t).tabIndex=active?0:-1;$(t).hidden=!active;});if(name==='portfolio')showPortfolioPanel(portfolioPanel);else stopPortfolio();}
 tabs.forEach((name,n)=>{const button=$('tab-'+name);button.addEventListener('click',()=>openTab(name));button.addEventListener('keydown',event=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)){event.preventDefault();const next=event.key==='Home'?0:event.key==='End'?tabs.length-1:(n+(event.key==='ArrowRight'?1:tabs.length-1))%tabs.length;openTab(tabs[next]);$('tab-'+tabs[next]).focus();}});});
for(let n=0;n<2;n++){
 const box=$('leg-'+n),select=$(n?'hedge-deployment':'primary-deployment');
 const connectionSelect=document.createElement('select');connectionSelect.id='connection-deployment-'+n;connectionSelect.setAttribute('aria-label',n?'Биржа второго аккаунта':'Биржа первого аккаунта');
 venues.forEach(([value,label])=>connectionSelect.append(new Option(label,value)));connectionSelect.value=n?'lighter-core-mainnet':'hyperliquid-mainnet-native';
 const connectionLabel=document.createElement('label');connectionLabel.textContent='Биржа';connectionLabel.append(connectionSelect);box.append(connectionLabel);
  connectionSelect.addEventListener('change',()=>{editConnection(n);conditional();});
 const title=document.createElement('p');title.className='connection-venue';box.append(title);
 fields.forEach(([name,label])=>{const wrap=input(label,name,{required:name!=='api_key_index'});wrap.querySelector('input').setAttribute('form','setup-'+n);box.append(wrap);});
 const signer=document.createElement('input');signer.name='signer';signer.type='hidden';box.append(signer);
 box.addEventListener('input',()=>{editConnection(n);});
 const hint=fieldHelp(box.querySelector('[name=api_key_index]').parentElement,'API key index — зарегистрированный слот ключа в аккаунте Lighter, не произвольное число. Укажите слот, к которому относится приватный API-ключ.');
 const setup=$('setup-'+n);box.append(setup);
 const technical=document.createElement('details');technical.id='connection-details-'+n;
 const technicalTitle=document.createElement('summary');technicalTitle.textContent='Сохранённая техническая информация';
 const info=document.createElement('p');info.id='connection-info-'+n;technical.append(technicalTitle,info);box.append(technical);connectionInfo(n);
  setup.append(input('Выделенный торговый ключ · не ключ основного кошелька','secret',{password:true}));
  setup.append(input('Адрес кошелька владельца EVEDEX','owner',{}));
 for(const [name,label,password] of [['api_key','API-ключ Extended',true],['stark_private_key','Закрытый Stark-ключ Extended',true],['stark_public_key','Публичный Stark-ключ Extended',false],['vault','Номер vault Extended · точное целое',false]])setup.append(input(label,name,{password}));
 setup.append(input('Новый пароль шифрования ключа · минимум 16 символов','passphrase',{password:true}));
 const button=document.createElement('button');button.type='submit';button.textContent='Сохранить подключение и зашифровать ключ';setup.append(button);
 function conditional(){
  title.textContent=connectionSelect.selectedOptions[0].textContent;
  const extended=connectionSelect.value==='extended-mainnet-starknet',lighter=connectionSelect.value.startsWith('lighter-');
   const evedex=connectionSelect.value==='evedex-arbitrum-one';
   const account=box.querySelector('[name=account]');account.parentElement.firstChild.textContent=lighter?'Account Index · числовой индекс аккаунта Lighter':extended?'Номер аккаунта Extended':evedex?'User ID аккаунта EVEDEX':'Адрес аккаунта';account.inputMode=lighter||extended?'numeric':'text';
   setup.querySelector('[name=secret]').parentElement.firstChild.textContent=lighter?'Приватный API-ключ Lighter':evedex?'Ключ зарегистрированного OCT-делегата EVEDEX':'Выделенный торговый ключ · не ключ основного кошелька';
   setup.querySelector('[name=api_key]').parentElement.firstChild.textContent=evedex?'API-ключ EVEDEX':'API-ключ Extended';
   const futures=isUsdtFutures(connectionSelect.value);
   if(futures){
    account.parentElement.firstChild.textContent=connectionSelect.value==='binance-usdm-mainnet'?'Binance Futures · accountAlias из /fapi/v3/balance':'UID аккаунта Bybit';
    setup.querySelector('[name=secret]').parentElement.firstChild.textContent='API Secret · ключ HMAC';
    setup.querySelector('[name=api_key]').parentElement.firstChild.textContent='API Key · торговля фьючерсами';
   }
  hint.hidden=!lighter;connectionInfo(n);
  const index=box.querySelector('[name=api_key_index]');
   index.closest('.field-help').hidden=!lighter;index.disabled=!lighter;index.required=lighter;
   index.pattern='[1-9][0-9]{0,2}';index.title=liveErrors.lighter_api_key_index_invalid;
   const visibleFields=extended?['api_key','stark_private_key','stark_public_key','vault']:evedex?['owner','api_key','secret']:futures?['api_key','secret']:['secret'];
   for(const name of ['owner','api_key','stark_private_key','stark_public_key','vault','secret']){const el=setup.querySelector('[name='+name+']'),visible=visibleFields.includes(name);el.parentElement.hidden=!visible;el.disabled=!visible;el.required=visible;}
   clearSecrets();
 }
 select.addEventListener('change',()=>{
  labelLegs();
  if(client.authenticated&&$('strategy-modal').open)loadLeg(n);else invalidate(true);
 });conditional();
}
function values(form){return Object.fromEntries(new FormData(form));}
function take(form){const data=values(form);form.querySelectorAll('input[type=password]').forEach(el=>el.value='');return data;}
function textTable(headers,rows){
 const table=document.createElement('table'),thead=document.createElement('thead'),tr=document.createElement('tr');
 headers.forEach(v=>{const th=document.createElement('th');th.textContent=v;tr.append(th);});thead.append(tr);table.append(thead);
 const tbody=document.createElement('tbody');rows.forEach(row=>{const tr=document.createElement('tr');row.forEach(value=>{const td=document.createElement('td');td.textContent=String(value??'—');tr.append(td);});tbody.append(tr);});table.append(tbody);return table;
}
let cardsSignature='';

 function openStrategyForm(strategy=null, edit=false){
 const clearPrevious=editSource&&!strategy;
 editSource=strategy?.id??null;saveSettingsOnly=edit;
 const serial=++draftGeneration;
 manualTargets.clear();
 targetPairKey='';
 spreadCostPct=null;
 historyRequest?.abort();
 historyKey=null;
 draftId=null;connectionTarget=null;
 const consent=$('create-flat-confirmed');
 consent.checked=false;consent.disabled=edit;consent.closest('label').hidden=edit;
 $('config-message').textContent='';$('config-connections').hidden=true;
 $('strategy-title').textContent=edit?'Параметры следующего запуска':strategy?'Перезапуск стратегии':'Новая стратегия';
 $('save-config').textContent=edit?'Сохранить параметры':strategy?'Подтвердить перезапуск':'Создать и запустить';
 const source=strategy?.restart_settings??strategy,policy=source?.intent.stepwise;
 const cycle=strategy?.points_cycle;
 const schedule=strategy?.restart_settings?source.schedule:cycle?.schedule;
 const form=$('config'),f=form.elements;
 form.inert=false;
 if(clearPrevious){
  // Reset form fields without resetting the dynamically populated account selectors.
  for(const field of form.querySelectorAll('input[name]')){
   field.value=field.defaultValue;field.setCustomValidity('');
  }
  f.farm_mode.value='funding';f.side.value=makerSide='buy';
  f.farm_mode.dispatchEvent(new Event('change'));
 }
 clearPointsPairs();
 if(source){
  f.farm_mode.value=pointsMode(policy)?'points':'funding';
  f.farm_mode.dispatchEvent(new Event('change'));
  f.side.value=makerSide=source.intent.side;
  for(const [n,leg] of source.legs.entries()){
   connectionSelects[n].selectedIndex=Array.from(connectionSelects[n].options).findIndex(opt=>sameConnection(opt.identity,leg.identity));
  }
  labelLegs();
  f.exit_mode.value=schedule?'cycles':'manual';updatePointsSchedule();
  for(const k of ['cycles','hold_min','hold_max','pause_min','pause_max'])f[k].value=schedule?.[k]??f[k].defaultValue;
  for(const k of ['notional_usd','order_notional_usd'])f[k].value=source.sizing_usd?.[k]??'';
  f.leverage.value=policy?.leverage??1;
  const name=(source.name_id??source.intent.id).replace(/-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i,'');
  f.label.value=name==='dn'||name==='points'||/^points-[0-9a-f]{32}-\d+$/.test(name)?'':name.slice(0,40);
  for(const [field,bps] of [['history_entry_pct',policy?.entry_target_bps],['history_exit_pct',policy?.exit_target_bps]]){
   f[field].value=bps==null?(pointsMode(policy)?f[field].defaultValue:''):shiftDecimal(bps,-2);
   if(bps!=null)manualTargets.add(f[field]);
   f[field].setCustomValidity('');
  }
  if(!source.sizing_usd)$('config-message').textContent='Прежний запуск сохранил количество контрактов, но не суммы в долларах. Укажите объём и шаг.';
  if(!pointsMode(policy)&&policy?.entry_target_bps==null)$('config-message').textContent+=' Для нового запуска укажите цели входа и выхода по спреду.';
 }
  const singleAccount=!source&&convergenceAccounts.length===1;
  for(const option of f.farm_mode.options){
   option.disabled=option.value==='convergence'?Boolean(source):singleAccount;
  }
  if(singleAccount)f.farm_mode.value='convergence';
  $('strategy-modal').showModal();
  if(f.farm_mode.value==='convergence'){
   f.farm_mode.dispatchEvent(new Event('change'));
   return;
  }
  stream.setVisible(!document.hidden);stream.setActive(true);
 updateFormCost();
 updateCreateButton();
 const ready=Promise.all([loadLeg(0),loadLeg(1)]);
 if(!source)return;
 form.inert=true;
 ready.then(()=>{
  if(serial!==draftGeneration||!$('strategy-modal').open)return;
  const legs=source.legs.map(leg=>({symbol:leg.public_symbol??leg.symbol,asset_id:leg.asset_id}));
  const savedPairs=schedule?(source.pairs??cycle.pairs):[legs];
  const pairs=savedPairs.map(pair=>pair.map((leg,n)=>marketRows[n].find(m=>m.supported&&m.symbol===leg.symbol&&
   (leg.asset_id==null||String(m.asset_id)===String(leg.asset_id)))));
  if(pairs.length&&pairs.every(pair=>pair.length===2&&pair.every(Boolean))){
   pairs[0].forEach((m,n)=>{pickers[n].setCatalog(marketRows[n],m.symbol);syncPrice(n);});
   if(schedule)queuedPairs.push(...pairs);
   paintPointsPairs();
  }else{
   $('config-message').textContent='Не удалось восстановить все инструменты или подключения. Выберите обе ноги и соберите очередь заново.';
  }
 }).finally(()=>{if(serial===draftGeneration){form.inert=false;updateCreateButton();}});
}
$('new-strategy').addEventListener('click',()=>openStrategyForm());
let convergenceDraft=null,convergenceAccounts=[],convergenceVersion=0,convergenceRevision=0;
// A screener link describes public markets only. Resolve both symbols against
// the selected account's catalogue; never import sizing, consent or order IDs.
function screenerPair(hash){
 if(!hash.startsWith('#convergence?'))return null;
 const params=new URLSearchParams(hash.slice('#convergence?'.length));
 const symbols=[params.get('a'),params.get('b')];
 if(params.get('venue')!=='hyperliquid-mainnet-native'||symbols[0]===symbols[1]||
    !symbols.every(s=>typeof s==='string'&&/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/.test(s)))return null;
 return {deployment:params.get('venue'),symbols};
}
let linkedPair=screenerPair(root.location.hash),formPair=null;
$('strategy-modal').addEventListener('close',()=>{formPair=null;});
function updateConvergenceForm(){
 const a=targetFields.symbol_a.value,b=targetFields.symbol_b.value;
 const distinct=a&&b&&a!==b;
 targetFields.symbol_b.setCustomValidity(a&&a===b?'Выберите другой контракт.':'');
 $('convergence-directions').textContent=distinct
  ?`При отклонении ${a}/${b} вверх: шорт ${a}, лонг ${b}. При отклонении вниз: лонг ${a}, шорт ${b}.`
  :a&&a===b?'Для схождения нужны два разных контракта.':'Направление лонга и шорта определит часовой сигнал.';
 const amount=previewDollars('convergence_notional');
 targetFields.convergence_notional.setCustomValidity(amount?'':'Введите положительный номинал на ногу.');
 $('save-config').disabled=createPending||!distinct||!targetFields.account.value||!$('config').checkValidity();
}
function setConvergenceStatus(row){
 convergenceAccounts=row.connection_catalog??(row.connections??[]).filter(Boolean);
 convergenceDraft=row.convergence_draft??null;
 const summary=$('convergence-summary');
 const runs=row.convergence_runs??[],signature=JSON.stringify(runs);
 summary.hidden=!runs.length;
 if(summary.dataset.signature===signature)return;
 summary.dataset.signature=signature;summary.replaceChildren();
 const phases={WAITING:'Ждёт нового часового сигнала',ENTRY:'Выставление и сверка первой лимитки',
  HEDGE:'Хедж исполненного номинала',VERIFYING:'Сверка обеих позиций',HOLDING:'Обе ноги открыты · ожидание цели',CLOSING:'Закрытие позиций',DONE:'Прогон завершён'};
 const reasons={target:'достигнута цель',timeout:'истекли 72 часа',maker_unfilled:'лимитка без исполнения',
  edge_gone:'отклонение исчезло до размещения',signal_expired:'сигнал устарел',incomplete_hedge:'неполный хедж',hedge_unavailable:'хедж недоступен'};
 for(const run of runs){
  const card=cardText(summary,'article','','strategy-card'),c=run.config;
  const [a,b]=c.legs.map(l=>l.symbol);
  cardText(card,'h2',`Торговля расхождения · ${a}/${b}`);
  cardText(card,'p',`${connectionLabel(c.identity)} · ${c.notional_usd} $ на ногу · плечо ×${c.leverage}`);
  const paused=!run.running&&run.phase!=='DONE';
  cardText(card,'p',`${paused?'Остановлена · ':''}${phases[run.phase]}${run.reason?' · '+(reasons[run.reason]??run.reason):''}`);
  if(run.signal){
   cardText(card,'p',`${run.signal.side>0?'Шорт '+a+' / лонг '+b:'Лонг '+a+' / шорт '+b} · цель A/B ${run.signal.target.toPrecision(7)} · до ${historyDate(run.signal.deadline)}`);
   cardText(card,'p',`Подтверждённые позиции: ${run.positions[0]} ${a} / ${run.positions[1]} ${b}`);
  }
  if(run.last_error)cardText(card,'p',run.last_error==='candles_unavailable'?'Нет полных часовых свечей. Повторяем чтение.':
   `Требуется сверка: ${liveErrors[run.last_error]??run.last_error}`);
  if(run.phase==='DONE')continue;
  const button=cardText(card,'button',paused?'Продолжить':'Остановить','secondary');
  button.type='button';button.addEventListener('click',()=>{
   if(paused&&!window.confirm('Продолжить исполнение этой стратегии с сохранённого состояния?'))return;
   action(card,()=>client.mutate(paused?'resume-convergence':'stop-strategy',{
    strategy_id:run.id,...(paused?{confirmed:true}:{})}),{errorText:liveErrorText});
  });
 }
}
async function loadConvergenceMarkets(){
 const version=++convergenceVersion;
 const current=()=>version===convergenceVersion&&$('strategy-modal').open&&targetFields.farm_mode.value==='convergence'&&client.authenticated;
 const selectors=[targetFields.symbol_a,targetFields.symbol_b];
 for(const select of selectors){select.replaceChildren(new Option('Выберите контракт',''));select.disabled=true;}
 $('retry-convergence').hidden=true;
 updateConvergenceForm();
 const identity=targetFields.account.selectedOptions[0]?.identity;
 if(!identity){
  $('convergence-status').textContent=convergenceAccounts.length?'Выберите подключение.':'Добавьте торговый аккаунт в разделе «Подключения».';
  return;
 }
 $('convergence-status').textContent='Загрузка контрактов выбранной биржи…';
 try{
  const result=await client.markets(identity.deployment);
  if(!current())return;
  const markets=result.markets.filter(m=>m.supported);
  if(result.deployment!==identity.deployment||markets.length<2)throw Error('INVALID_PAIR');
  for(const [n,select] of selectors.entries()){
   for(const market of markets){
    const option=new Option(market.symbol,market.symbol);option.assetId=market.asset_id;select.append(option);
   }
    if(formPair){
     if(identity.deployment===formPair.deployment&&markets.some(m=>m.symbol===formPair.symbols[n]))select.value=formPair.symbols[n];
    }else{
     const saved=sameConnection(identity,convergenceDraft?.config.identity)?convergenceDraft.config.legs[n]:null;
     if(saved&&markets.some(m=>m.symbol===saved.symbol&&m.asset_id===saved.asset_id))select.value=saved.symbol;
    }
   select.disabled=false;
  }
   $('convergence-status').textContent=formPair&&selectors.some(select=>!select.value)
    ?'Не удалось сопоставить пару из скринера с каталогом подключения. Проверьте контракты.'
    :'После запуска бот ждёт новый сигнал. Выход из браузера не останавливает стратегию.';
 }catch(error){
  if(!current())return;
  $('convergence-status').textContent='Не удалось получить два доступных контракта. Повторите загрузку или выберите другую биржу.';
  $('retry-convergence').hidden=false;
 }
 updateConvergenceForm();
}
function fillConvergenceForm(){
 const c=formPair?null:convergenceDraft?.config,account=targetFields.account;
 const accounts=formPair?convergenceAccounts.filter(id=>id.deployment===formPair.deployment):convergenceAccounts;
 convergenceRevision=convergenceDraft?.revision??0;
 account.replaceChildren(new Option('Выберите подключение',''));
 for(const [n,id] of accounts.entries()){
  const option=new Option(connectionLabel(id),String(n));option.identity=id;account.append(option);
   if(c?sameConnection(id,c.identity):accounts.length===1)account.value=option.value;
 }
 $('convergence-connect').hidden=accounts.length>0;
 targetFields.convergence_notional.value=c?.notional_usd??'';
 targetFields.convergence_leverage.value=c?.leverage??1;
 loadConvergenceMarkets();
}
$('retry-convergence').addEventListener('click',loadConvergenceMarkets);
targetFields.account.addEventListener('change',loadConvergenceMarkets);
$('convergence-connect').addEventListener('click',()=>{$('strategy-modal').close();openTab('connections');});
function saveConvergence(){
 const config={identity:targetFields.account.selectedOptions[0].identity,
  legs:[targetFields.symbol_a,targetFields.symbol_b].map(s=>({symbol:s.value,asset_id:s.selectedOptions[0].assetId})),
  notional_usd:previewDollars('convergence_notional'),leverage:targetFields.convergence_leverage.valueAsNumber};
 return client.mutate('save-convergence',{config,revision:convergenceRevision});
}
$('config-connections').addEventListener('click',()=>{$('strategy-modal').close();openTab('connections');openConnection(connectionTarget?.leg??null,connectionTarget?.field??null);});
$('prepare-connections').addEventListener('click',()=>openTab('connections'));
$('close-strategy').addEventListener('click',()=>{$('strategy-modal').close();});
$('cancel-strategy').addEventListener('click',()=>{$('strategy-modal').close();});
$('strategy-modal').addEventListener('close',()=>pickers.forEach(picker=>picker.close()));

function cardText(parent,tag,value,className){
 const node=document.createElement(tag);node.textContent=value;
 if(className)node.className=className;
 parent.append(node);return node;
}
function durationHMS(seconds){
 const pad=value=>String(value).padStart(2,'0');
 return `${pad(Math.floor(seconds/3600))}:${pad(Math.floor(seconds/60)%60)}:${pad(seconds%60)}`;
}
function updateStrategyClocks(){
 const now=Date.now()/1000;
 for(const clock of document.querySelectorAll('.strategy-clock')){
  const countdown=clock.dataset.deadline!==undefined;
  const elapsed=countdown?Math.ceil(Number(clock.dataset.deadline)-now):
   Math.floor(Number(clock.dataset.end??now)-Number(clock.dataset.start??now));
  const seconds=Math.max(0,elapsed);
  const pad=value=>String(value).padStart(2,'0');
  const duration=countdown?`${pad(Math.floor(seconds/60))}:${pad(seconds%60)}`:
   durationHMS(seconds);
  const text=clock.dataset.plan!==undefined
   ?`${clock.dataset.start===undefined?'—':duration} / ${clock.dataset.plan}`
   :`${countdown?'До паузы':'Удержание'}: ${duration}`;
  if(clock.textContent!==text)clock.textContent=text;
 }
}
setInterval(updateStrategyClocks,1000);
function closedDollarResult(state,settledFunding){
 let gross=0,fees=0,feesKnown=true;
 for(const leg of ['primary','hedge']){
  const entry=state.analytics?.[leg],close=state.exit.analytics?.[leg];
  if(!entry?.average_price||!close?.average_price||Number(entry.quantity)!==Number(close.quantity))return null;
  const long=(state.intent.side==='buy')===(leg==='primary');
  gross+=(close.average_price-entry.average_price)*entry.quantity*(long?1:-1);
  for(const fill of [entry,close]){
   const amounts=Object.entries(fill.fees_by_currency||{});
   if(!amounts.length||amounts.some(([currency])=>!['USD','USDC','USDT'].includes(currency)))feesKnown=false;
   else fees+=amounts.reduce((sum,[,amount])=>sum+Number(amount),0);
  }
 }
 const funding=settledFunding==null?null:Number(settledFunding);
 return {gross,funding,fees:feesKnown?fees:null,
         total:funding!=null&&feesKnown?gross+funding-fees:null};
}
function dollars(value,maximumFractionDigits=6){
 return value==null?'нет данных':value.toLocaleString('ru-RU',{style:'currency',currency:'USD',currencyDisplay:'narrowSymbol',minimumFractionDigits:2,maximumFractionDigits});
}
function feeText(value,currency){
 return Number(value).toLocaleString('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2})+' '+currency;
}
const pointsCosts=new Map();
function updateFormCost(){
 const panel=$('points-form-cost');
 panel.hidden=$('config').elements.farm_mode.value!=='points';
 delete panel.dataset.pointsCost;
 if(panel.hidden)return;
 if(editSource)panel.dataset.pointsCost=editSource;
 panel.textContent=editSource?'Считаем расходы на фарм…':'Потрачено: 0 $ · новая серия ещё не запущена.';
 refreshCostPanels();
}
function costPanel(parent,id){
 const panel=cardText(parent,'div','','points-cost');
 panel.dataset.pointsCost=id;
 panel.textContent='Считаем расходы на фарм…';
}
function costSummary(label,row){
 const amount=row.cost??row.before_funding;
 let text=`${label} · закрыто циклов: ${row.closed}`;
 if(row.closed){
  if(amount!=null){
   text+=` · ${Number(amount)<0?'Прибыль':'Потрачено'}${row.missing?' по подтверждённым циклам':''}: ≈ ${dollars(Math.abs(Number(amount)))}`;
   if(row.cost==null)text+=' (без фандинга)';
  }else text+=' · итог неизвестен: не все комиссии подтверждены';
  const money=n=>n==null?'нет данных':dollars(Number(n));
  text+=`\nКомиссии: ${money(row.fees)} · PnL сделок: ${money(row.pnl)} · Фандинг: ${money(row.funding)}`;
 }
 if(row.unfinished)text+=` · Комиссии незавершённых циклов: ${row.unfinished_fees==null?'нет данных':dollars(Number(row.unfinished_fees))}`;
 if(row.missing)text+=` · Неполные данные: нет подтверждённого результата для ${row.missing} циклов`;
 return text;
}
function refreshCostPanels(){
 if(!client.authenticated||document.hidden)return;
 for(const panel of document.querySelectorAll('[data-points-cost]')){
  if(!panel.getClientRects().length)continue;
  const id=panel.dataset.pointsCost;
  let entry=pointsCosts.get(id);
  if(!entry){entry={text:'Считаем расходы на фарм…',next:0};pointsCosts.set(id,entry);}
  if(entry.next<=Date.now()){
   entry.next=Infinity;
   client.pointsCost(id).then(data=>{
    entry.text=costSummary('Расход за серию',data.series);
    if(data.has_other_runs)entry.text+='\n'+costSummary('Все прогоны этой стратегии',data.all_runs);
   }).catch(()=>{entry.text='Расход за серию: не удалось обновить данные.';}).finally(()=>{
    entry.next=Date.now()+15000;
    if(pointsCosts.get(id)===entry)refreshCostPanels();
   });
  }
  if(panel.textContent!==entry.text)panel.textContent=entry.text;
 }
}
const historyList=$('trade-history-list'),historyStatus=$('trade-history-status');
const historyStats=$('history-stats'),historyStatsStatus=$('history-stats-status');
const historyFilter=$('trade-history-filter'),historyRefresh=$('refresh-trade-history');
const historyCapture=$('capture-history-balances'),historyCaptureStatus=$('history-capture-status');
const historyModal=$('history-modal'),historyCard=$('history-card');
const historyPageSize=10;
let portfolioPanel='overview',portfolioData=null,portfolioFlight=null,portfolioTimer;
const portfolioDays=$('portfolio-days'),portfolioVenue=$('portfolio-venue');
const portfolioMoney=new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2});
const portfolioPrice=new Intl.NumberFormat('ru-RU',{maximumSignificantDigits:10});
const venueName=id=>venues.find(([key])=>key===id)?.[1]||id;
function stopPortfolio(){
 clearTimeout(portfolioTimer);
 portfolioFlight?.abort();
 portfolioFlight=null;
}
function resetPortfolio(){
 stopPortfolio();
 portfolioData=null;
 $('portfolio-total').textContent='—';
 for(const id of ['portfolio-positions','portfolio-status','portfolio-empty','portfolio-change','portfolio-chart','portfolio-chart-caption'])$(id).replaceChildren();
 $('portfolio-plot').hidden=true;
 portfolioVenue.replaceChildren(new Option('Все биржи',''));
}
function showPortfolioPanel(name){
 portfolioPanel=name;
 for(const panel of ['overview','history']){
  const active=panel===name,button=$('tab-'+panel);
  button.setAttribute('aria-selected',String(active));button.tabIndex=active?0:-1;
  $(panel).hidden=!active;
 }
 stopPortfolio();
 if(name==='history')loadTradeHistory();
 else refreshPortfolio();
}
for(const name of ['overview','history']){
 const button=$('tab-'+name);
 button.addEventListener('click',()=>showPortfolioPanel(name));
 button.addEventListener('keydown',event=>{
  if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
  event.preventDefault();
  const next=event.key==='Home'?'overview':event.key==='End'?'history':name==='overview'?'history':'overview';
  showPortfolioPanel(next);$('tab-'+next).focus();
 });
}
function renderPortfolioPositions(){
 const body=$('portfolio-positions');body.replaceChildren();
 if(!portfolioData)return;
 const matches=p=>!portfolioVenue.value||p.venue===portfolioVenue.value;
 for(const p of portfolioData.positions.filter(matches)){
  const row=body.insertRow();
  row.insertCell().textContent=venueName(p.venue);
  if(p.stale)cardText(row.cells[0],'small','Устарело · '+historyDate(p.at));
  row.insertCell().textContent=p.symbol;
  const size=row.insertCell();
  cardText(size,'strong',p.size_usd==null?'—':'$'+portfolioMoney.format(p.size_usd));
   cardText(size,'small',[p.side==='long'?'Лонг':'Шорт',p.quantity].filter(Boolean).join(' · '));
  for(const price of [p.price,p.liquidation])row.insertCell().textContent=price==null?'—':portfolioPrice.format(price);
  const pnl=row.insertCell();
  pnl.title=p.venue==='evedex-arbitrum-one'?'USDT':'USDC';
  pnl.textContent=p.pnl==null?'—':(Number(p.pnl)>0?'+':'')+portfolioMoney.format(p.pnl);
  pnl.className=Number(p.pnl)>0?'portfolio-gain':Number(p.pnl)<0?'portfolio-loss':'';
 }
 const accounts=portfolioData.accounts.filter(matches);
 $('portfolio-empty').textContent=body.rows.length?'':!accounts.length?'Нет подключённых счетов.':
  accounts.some(a=>a.stale)?'Нет свежих данных по всем выбранным биржам.':'Открытых позиций нет.';
}
function renderPortfolioChart(data,days){
 const svg=$('portfolio-chart'),caption=$('portfolio-chart-caption'),change=$('portfolio-change');
 svg.replaceChildren();change.textContent='';
 const plot=portfolioPlot(data,days);
 $('portfolio-plot').hidden=!plot;
 if(!plot){caption.textContent='История накапливается. Снимки сохраняются каждые 5 минут, пока работает бот.';return;}
 const {start,end,low,high,path,full,delta}=plot;
 const timeLabel=at=>new Date(at*1000).toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'});
 $('portfolio-from').textContent=timeLabel(start);$('portfolio-to').textContent=timeLabel(end);
 $('portfolio-low').textContent=portfolioMoney.format(low);$('portfolio-high').textContent=portfolioMoney.format(high);
 svg.setAttribute('aria-label',`Баланс в USDT с ${timeLabel(start)} по ${timeLabel(end)}`);
 caption.textContent=(full?'':'Показана доступная часть периода. ')+'Баланс в USDT · разрывы означают пропуск данных или смену состава счетов.';
 const line=document.createElementNS('http://www.w3.org/2000/svg','path');
 line.setAttribute('d',path);svg.append(line);
 if(delta!=null){
  const period=full?'за '+portfolioDays.selectedOptions[0].textContent:'за показанный период';
  change.textContent=`${delta>0?'+':''}${portfolioMoney.format(delta)} USDT ${period}`;
 }
}
async function refreshPortfolio(){
 if(portfolioFlight||!client.authenticated||$('portfolio').hidden||portfolioPanel!=='overview'||document.hidden)return;
 const request=new AbortController();portfolioFlight=request;
 const days=Number(portfolioDays.value);
 if(!portfolioData)$('portfolio-status').textContent='Загружаем данные бирж…';
 try{
  const data=await client.portfolio(days,request.signal);
  if(request!==portfolioFlight)return;
  portfolioData=data;
  const filter=portfolioVenue.value;
  const connected=[...new Set(data.accounts.map(a=>a.venue))];
  portfolioVenue.replaceChildren(new Option('Все биржи',''),...connected.map(id=>new Option(venueName(id),id)));
  if(connected.includes(filter))portfolioVenue.value=filter;
  $('portfolio-total').textContent=data.total==null?'—':portfolioMoney.format(data.total)+' USDT';
  const messages=[`Снимок: ${historyDate(data.at)}`];
  if(!data.complete&&data.accounts.length)messages.push('Неполный баланс');
  if(data.fx_missing)messages.push('Нет свежего курса к USDT');
  if(data.missing_balances.length)messages.push('Нет оценки счёта: '+data.missing_balances.map(venueName).join(', '));
  for(const a of data.accounts.filter(a=>a.stale))messages.push(`${venueName(a.venue)}: ${a.at?'последний ответ '+historyDate(a.at):'нет данных'}`);
  $('portfolio-status').textContent=messages.join(' · ');
  renderPortfolioChart(data,days);renderPortfolioPositions();
 }catch(error){
  if(request===portfolioFlight)$('portfolio-status').textContent='Не удалось обновить кабинет.'+(portfolioData?' Последний снимок: '+historyDate(portfolioData.at):'');
 }finally{
  if(request===portfolioFlight){portfolioFlight=null;portfolioTimer=setTimeout(refreshPortfolio,15000);}
 }
}
portfolioDays.addEventListener('change',()=>{stopPortfolio();refreshPortfolio();});
portfolioVenue.addEventListener('change',renderPortfolioPositions);
document.addEventListener('visibilitychange',()=>{stopPortfolio();if(!document.hidden)refreshPortfolio();});
let historyRows=[],historyPage=0,historyDetailVersion=0;
const deletedHistoryIds=new Set();
for(const [deployment,name] of venues)$('history-venue').append(new Option(name,deployment));
function resetTradeHistory(){
 historyRows=[];historyPage=0;
 deletedHistoryIds.clear();
 historyDetailVersion++;
 if(historyModal.open)historyModal.close();
 historyCard.replaceChildren();
 $('history-pagination').hidden=true;
 historyList.replaceChildren();
 historyStats.replaceChildren();
 historyStatus.textContent='';
 historyStatsStatus.textContent='';
 historyCaptureStatus.textContent='';
 historyRefresh.disabled=false;
 historyCapture.disabled=false;
 historyFilter.reset();
}
function historyDate(at){
 return at==null?'нет данных':new Date(Number(at)*1000).toLocaleString('ru-RU');
}
function runTitle(row){
 if(row.convergence)return 'Торговля расхождения';
 const name=strategyName(row.name_id??row.id);
 const label=name==='points'?'Фарм поинтов':name;
 const cycle=row.cycle==null?'':` · цикл ${row.cycle} из ${row.cycles}`;
 return row.run_number==null?label:`${label} · прогон ${row.run_number}${cycle}`;
}
function historyTitle(row){
 const symbols=[...new Set(row.legs.map(leg=>leg.symbol).filter(Boolean))].join(' / ');
 return [symbols,runTitle(row)].filter(Boolean).join(' · ');
}
async function openHistoryCard(row){
 const version=++historyDetailVersion;
 const active=()=>version===historyDetailVersion&&historyModal.open;
 $('history-title').textContent=historyTitle(row);
 historyCard.replaceChildren();
 const legs=cardText(historyCard,'div','','pair');
 if(row.cycle!=null||row.points)costPanel(historyCard,row.name_id??row.id);
 row.legs.forEach((leg,n)=>{
  const fieldset=cardText(legs,'fieldset','');
  const venue=venues.find(v=>v[0]===leg.deployment)?.[1]||leg.deployment;
  const side=(row.side==='buy')===(n===0)?'Лонг':'Шорт';
  cardText(fieldset,'legend',`${side} · ${venue}`);
   cardText(fieldset,'p',`${leg.symbol} · ${leg.quantity??row.quantity}`);
 });
 if(row.no_fills){
  cardText(historyCard,'p',`Вход завершён без сделок${row.original_target==null?'':' · исходная цель '+row.original_target} · ${historyDate(row.closed_at)}`);
  historyModal.showModal();
  refreshCostPanels();
  return;
 }
 cardText(historyCard,'p',`Вход: ${historyDate(row.opened_at)} · Выход: ${historyDate(row.closed_at)}`);
 if(row.original_target!=null)cardText(historyCard,'p',`Исходная цель: ${row.original_target} · принят и закрыт объём ${row.quantity} на ногу.`);
 const result=cardText(historyCard,'fieldset','');
 cardText(result,'legend','Итог');
 cardText(result,'p',`PnL по сделкам: ${dollars(Number(row.trade_pnl))}`);
 const fees=Object.entries(row.fees).map(([currency,value])=>feeText(value,currency)).join(' / ');
 cardText(result,'p',`Комиссии: ${row.fees_complete?fees:fees?fees+' · неполные данные':'нет данных'}`);
 const message=cardText(result,'p','Проверяем начисления…');
 message.setAttribute('role','status');
 historyModal.showModal();
 refreshCostPanels();
 try{
  const data=await client.tradeHistory(row.id);
  if(!active()||data.id!==row.id)return;
  const policy=data.parameters?.policy,amounts=data.parameters?.sizing_usd;
  if(policy){
   cardText(historyCard,'p',`Параметры прогона: ${amounts?`${amounts.notional_usd} $ на ногу · шаг ${amounts.order_notional_usd} $`:`цель ${policy.total_target} · шаг ${policy.per_order_step}`}`);
   if(policy.entry_target_bps!=null)cardText(historyCard,'p',`Цель входа ${targetPercent(policy.entry_target_bps)} · цель выхода ${targetPercent(policy.exit_target_bps)}`);
  }
  if(data.schedule){
   const s=data.schedule;
   cardText(historyCard,'p',`Очередь: ${data.pairs.map(pair=>pair.map(leg=>leg.symbol).join(' / ')).join(' → ')}. Удержание ${s.hold_min}–${s.hold_max} мин · пауза ${s.pause_min}–${s.pause_max} мин.`);
  }
  message.textContent=`Фандинг: ${data.funding_usdc==null?'нет данных':dollars(Number(data.funding_usdc))}`;
  cardText(result,'p',`Итог с комиссиями и фандингом: ${data.net_usd==null?'нет данных':dollars(Number(data.net_usd))}`);
  const trades=data.fills.map(f=>[
   f.stage==='entry'?'Вход':'Выход',row.convergence?f.symbol:venues.find(v=>v[0]===f.deployment)?.[1]||f.deployment,
   f.quantity,f.price,historyDate(f.executed_at),f.fee==null?'нет данных':feeText(f.fee,f.fee_currency)
  ]);
  const table=cardText(historyCard,'div','','history-fills');
  cardText(table,'h3','Детали сделок');
  table.append(textTable(['Этап',row.convergence?'Контракт':'Биржа','Объём','Цена','Время','Комиссия'],trades));
 }catch(error){
  if(active()&&error.message!=='STALE')message.textContent='Не удалось загрузить детали. Закройте и откройте карточку ещё раз.';
 }
}
function renderHistoryPage(){
 const pages=Math.max(1,Math.ceil(historyRows.length/historyPageSize));
 historyPage=Math.max(0,Math.min(historyPage,pages-1));
 $('history-pagination').hidden=!historyRows.length;
 $('history-page').textContent=`Страница ${historyPage+1} из ${pages}`;
 $('history-prev').disabled=historyPage===0;
 $('history-next').disabled=historyPage>=pages-1;
 historyList.replaceChildren();
 const start=historyPage*historyPageSize;
 for(const row of historyRows.slice(start,start+historyPageSize)){
  const line=cardText(historyList,'article','','strategy-card');
  const title=historyTitle(row);
  cardText(line,'h3',`${title} · ${historyDate(row.closed_at)}`);
  const amount=row.convergence?row.legs.map(l=>`${l.quantity} ${l.symbol}`).join(' / '):`${row.quantity} ${row.legs[0].symbol} на ногу`;
  cardText(line,'p',row.no_fills?`${row.legs[0].symbol} · вход завершён без сделок`:`${amount} · ${dollars(Number(row.trade_pnl))} до комиссий`);
  const actions=cardText(line,'div','','actions');
  const open=cardText(actions,'button','Открыть');
  open.type='button';
  open.addEventListener('click',()=>openHistoryCard(row));
  const remove=cardText(actions,'button','Удалить из истории','secondary');
  remove.type='button';
  remove.addEventListener('click',async()=>{
   if(remove.disabled||!window.confirm(`Удалить ${title} из истории? Журналы сделок сохранятся.`))return;
   remove.disabled=true;
   const generation=client.generation;
   try{
    const data=await client.deleteTradeHistory(row.id);
    if(data?.id!==row.id||data.deleted!==true)throw Error('INVALID_HISTORY_RESPONSE');
    deletedHistoryIds.add(row.id);
    historyRows=historyRows.filter(item=>item.id!==row.id);
    renderHistoryPage();
    historyStatus.textContent=historyRows.length?'Запись удалена из истории.':'Подтверждённых закрытых стратегий по фильтру нет.';
   }catch(error){
    if(error.message!=='STALE'&&generation===client.generation)historyStatus.textContent='Не удалось удалить запись.';
   }finally{remove.disabled=false;}
  });
 }
}
$('close-history').addEventListener('click',()=>historyModal.close());
$('history-prev').addEventListener('click',()=>{historyPage--;renderHistoryPage();});
$('history-next').addEventListener('click',()=>{historyPage++;renderHistoryPage();});
async function loadTradeHistory(){
 if(historyRefresh.disabled||!client.authenticated)return;
 const generation=client.generation;
 const {deployment,from,to}=values(historyFilter);
 const start=from?new Date(`${from}T00:00:00`).getTime()/1000:null;
 const lastDay=to?new Date(`${to}T00:00:00`):null;
 if(lastDay)lastDay.setDate(lastDay.getDate()+1);
 const end=lastDay?lastDay.getTime()/1000:null;
 if(start!==null&&end!==null&&end<=start){
  historyStatus.textContent='Дата окончания должна быть не раньше начала.';
  return;
 }
 const useStats=start!==null&&end!==null&&end-start<=31*86400+3600;
 historyRefresh.disabled=true;
 historyStatus.textContent='Загружаем историю…';
 historyStats.replaceChildren();
 historyStatsStatus.textContent=useStats?'Загружаем статистику…':
  start!==null&&end!==null?'Для статистики выбери не больше 31 дня.':'Укажи обе даты, чтобы увидеть статистику.';
 const tasks=[client.tradeHistory().then(data=>{
  historyRows=data.strategies.filter(row=>!deletedHistoryIds.has(row.id)
   &&(!deployment||row.legs.some(leg=>leg.deployment===deployment))
   &&(start===null||row.closed_at>=start)&&(end===null||row.closed_at!==null&&row.closed_at<end));
  historyPage=0;
  renderHistoryPage();
  historyStatus.textContent=historyRows.length?'':'Подтверждённых закрытых стратегий по фильтру нет.';
  if(data.skipped)historyStatus.textContent+=` Не удалось прочитать записей: ${data.skipped}.`;
 }).catch(error=>{
  if(error.message!=='STALE'&&generation===client.generation)historyStatus.textContent='Не удалось загрузить историю.';
 })];
 if(useStats)tasks.push(client.historyStats(start,end,deployment).then(data=>{
  const balance=s=>{
   if(!s)return 'нет снимка';
   const basis={shared_usdc:'общий USDC',perp_equity:'капитал перп-счёта',collateral:'залог'}[s.basis];
   return `${dollars(Number(s.amount))} · ${basis} · ${historyDate(s.at)}`;
  };
  if(data.accounts.length)historyStats.append(textTable(['Биржа и счёт','Фандинг за период','Баланс на начало','Баланс на конец'],data.accounts.map(row=>[
   `${venues.find(v=>v[0]===row.deployment)?.[1]||row.deployment} · …${row.account_tail}`,
   row.funding_usdc==null?'нет данных':dollars(Number(row.funding_usdc)),
   balance(row.start_balance),balance(row.end_balance)
  ])));
  historyStatsStatus.textContent=data.accounts.length?'Фандинг показан по операциям подключённых счетов за указанные даты.':'Нет подключённых счетов по этому фильтру.';
 }).catch(error=>{
  if(error.message!=='STALE'&&generation===client.generation)historyStatsStatus.textContent='Не удалось загрузить статистику.';
 }));
 await Promise.all(tasks);
 if(generation===client.generation)historyRefresh.disabled=false;
}
historyFilter.addEventListener('submit',event=>{event.preventDefault();loadTradeHistory();});
historyCapture.addEventListener('click',async()=>{
 if(historyCapture.disabled||!client.authenticated)return;
 const generation=client.generation;
 historyCapture.disabled=true;
 historyCaptureStatus.textContent='Проверяем текущие балансы…';
 try{
  const data=await client.captureHistoryBalances(values(historyFilter).deployment);
  historyCaptureStatus.textContent=`Сохранено снимков: ${data.captured} из ${data.requested} счетов.`;
  await loadTradeHistory();
 }catch(error){
  if(error.message!=='STALE'&&generation===client.generation)historyCaptureStatus.textContent='Не удалось сохранить снимки.';
 }finally{if(generation===client.generation)historyCapture.disabled=false;}
});

 function strategyOverview(card,strategy,s,running,primary){
 const exit=s?.exit,closed=exit?.status==='COMPLETED_CONFIRMED';
 const ticker=strategy.legs[0]?.symbol?.replace(/^io:/,'')||'Стратегия';
 const meta=cardText(card,'div','','strategy-card-meta');
 cardText(meta,'small',runTitle(strategy),'eyebrow');
 const points=pointsMode(strategy.intent.stepwise);
 if(points)costPanel(card,strategy.name_id??strategy.id);
 const timing=points?cardText(meta,'div','','points-card-timing'):meta;
 const heading=cardText(card,'div','','card-heading');cardText(heading,'h2',ticker);
 strategy.legs.forEach((leg,n)=>{
  const buy=(strategy.intent.side==='buy')===(n===0);
  const venue=venues.find(v=>v[0]===leg.deployment)?.[1]||leg.deployment;
  const symbol=leg.public_symbol??leg.symbol;
  cardText(heading,'span',(buy?'Лонг':'Шорт')+' · '+venue+' · '+symbol,buy?'leg-long':'leg-short');
 });
 const summary=cardText(card,'div','','position-summary');
 const holding=strategy.status==='COMPLETED_CONFIRMED'&&!exit;
 const exitStatus=exit?.status==='WAITING'&&running?'Ожидание условий закрытия':statusText(exit?.status,{running});
  cardText(summary,'strong',closed?'Обе ноги закрыты':exit?'Выход · '+exitStatus:holding?'Удержание':statusText(strategy.status,{running,policy:strategy.intent.stepwise}));
 if(exit?.exit_target_bps!=null&&!closed)cardText(summary,'span','','strategy-exit-progress');
  cardText(summary,'span',`Цель: ${strategy.intent.quantity} ${ticker}`);
  if(s?.accepted_quantity!=null)cardText(summary,'span',`Принятый объём: ${s.accepted_quantity} ${ticker}`);
  if(running&&s?.entry_deadline&&!exit&&['WAITING','NEW','RUNNING'].includes(s.status)){
    const deadline=new Date(s.entry_deadline*1000).toLocaleTimeString('ru-RU');
   const settling=Date.now()/1000>=s.entry_deadline&&['PRIMARY_PENDING','HEDGE_PENDING'].includes(s.phase);
   const clock=cardText(timing,'span','','strategy-clock');
   clock.dataset.deadline=s.entry_deadline;
   clock.title=`Попытка входа №${s.entry_attempt} · набор до ${deadline}`;
   if(settling)cardText(summary,'span','Час входа истёк. До решения по объёму бот должен сверить заявки и завершить хедж.');
  }
  const cycle=strategy.points_cycle;
  if(points||s?.status==='COMPLETED_CONFIRMED'){
   const start=cycle?.hold_started_at??s?.journal?.findLast(e=>['completed_confirmed_positions_remain_open','entry_decision_accept'].includes(e.event))?.at;
   if(points||start!=null){
    if(points)cardText(timing,'small','Удержание · прошло / план');
    const clock=cardText(timing,'span','','strategy-clock');
    if(primary)clock.id='strategy-hold-time';
    if(start!=null)clock.dataset.start=start;
    if(points){
     let plan='до ручного выхода';
     if(cycle){
      plan=`${cycle.hold_min}–${cycle.hold_max} мин`;
      if(cycle.hold_seconds!=null)plan=durationHMS(cycle.hold_seconds);
      else if(cycle.hold_min===cycle.hold_max)plan=durationHMS(cycle.hold_min*60);
      cardText(timing,'span',`Цикл ${cycle.cycle} из ${cycle.total}`,'points-card-cycle');
     }
     clock.dataset.plan=plan;
    }
    if(exit?.journal?.length)clock.dataset.end=exit.journal[0].at;
   }
  }
   const policy=strategy.intent.stepwise;
  if(pointsMode(policy)){
   cardText(summary,'span','Фарм поинтов · без порога спреда');
  }else if(policy&&!holding&&!exit){
    const threshold=policy.entry_target_bps??s?.active_entry_min_bps??policy.buffer_bps??policy.min_entry_edge_bps??0;
    if(running&&policy.maker_timeout_seconds===60&&policy.mode==='DN_PRIVATE_INDEPENDENT_V1'){
     const quotes=cardText(summary,'div','','strategy-entry-quotes');
      cardText(quotes,'span','','strategy-entry-spread');
      if(policy.entry_target_bps!=null)cardText(quotes,'span','','strategy-maker-spread');
     cardText(quotes,'span','','strategy-entry-target');
    }
    else cardText(summary,'span',`Порог входа: ${spreadPercent(threshold)} · до комиссий`);
  }
 if(s){
   cardText(summary,'span',`Вход: ${s.primary_filled} / ${s.hedge_filled}`);
   const notice=hedgeNotice(s,running);
   if(notice)cardText(summary,'span',notice);
 }
 const result=cardText(card,'div','','position-result');
  const pnl=closed?closedDollarResult(s,positionFunding?.id===strategy.id?positionFunding.funding_usdc:null):null;
  cardText(result,'strong',closed?'Фактический результат':'Если закрыть сейчас');
  const amount=cardText(result,'b',pnl?.total!=null?dollars(pnl.total):'—');
  if(closed){
   cardText(result,'small',pnl?.total!=null?'Цена обеих ног + чистый фандинг − уплаченные комиссии':
    'Для итога не хватает данных: '+[pnl?.funding==null?'фандинг':null,pnl?.fees==null?'комиссии':null].filter(Boolean).join(', '));
  }else{
    if(primary){amount.id='position-quote';cardText(result,'small','').id='position-quote-note';}
    amount.dataset.strategy=strategy.id;amount.title='Нет подтверждённой оценки выхода на весь объём';
  }
 const grid=cardText(card,'div','','position-grid');
 function column(title,rows){
  const block=cardText(grid,'div','','position-column');cardText(block,'h3',title);
  const list=cardText(block,'dl','');
   for(const [label,value,id] of rows){const pair=cardText(list,'div','');cardText(pair,'dt',label);const field=cardText(pair,'dd',value??'—');if(id&&primary)field.id=id;}
 }
 const analytics=strategy.analytics||{};
 const prices=['primary','hedge'].map(key=>analytics[key]?.average_price);
 const [buy,sell]=strategy.intent.side==='buy'?prices:[prices[1],prices[0]];
 const spread=buy&&sell?spreadPercent((sell-buy)/buy*10000):null;
 column('Как вошли',[['Спред по сделкам входа',spread],...prices.map((p,n)=>[
  'Средняя '+((strategy.intent.side==='buy')===(n===0)?'покупка':'продажа'),p==null?null:Number(p).toLocaleString('ru-RU',{maximumSignificantDigits:10})]),
  ...['primary','hedge'].map((leg,n)=>['Комиссии · '+(n?'вторая':'первая'),Object.entries(analytics[leg]?.fees_by_currency||{}).map(([currency,value])=>feeText(value,currency)).join(', ')||null])]);
 column(closed?'Итог выхода':'Сейчас',closed?[
  ['Фандинг начислен',pnl?.funding==null?null:dollars(pnl.funding)],
  ['Ценовой P/L двух ног',pnl?.gross==null?null:dollars(pnl.gross,2)],
  ['Комиссии',pnl?.fees==null?null:dollars(pnl.fees,2)]
 ]:[
  ['Исполнимый S выхода (шорт / лонг)',null,'position-spread'],
   pointsMode(policy)?['Режим выхода','Без ожидания спреда']:(exit?.exit_target_bps??(!exit?policy?.exit_target_bps:null))!=null?['Цель выхода S ≤',targetPercent(exit?.exit_target_bps??policy.exit_target_bps)]:
   [exit?.entry_basis?'Порог вход + выход':'Порог выхода',exit?.min_spread_bps==null?null:spreadPercent(exit.active_min_spread_bps??exit.min_spread_bps)],
  ['uPnL двух ног',null,'position-upnl'],['Фандинг начислен',null,'position-earned-funding'],['Текущий чистый фандинг, %/ч',null,'position-funding']]);
}
function renderFundingMonitor(card,strategy,run,row,expanded){
 const monitor=run.state?.funding_monitor;
 if(!monitor)return;
 const usd=value=>value==null?'нет данных':dollars(Number(value));
 const id=strategy.id,signature=monitor.warnings.map(w=>w.code).join(',');
 if(!signature)acknowledgedFunding.delete(id);
 const panel=cardText(card,'section','','funding-monitor');
 if(signature){
  cardText(panel,'strong',acknowledgedFunding.get(id)===signature?'Удержание продолжается':'Предупреждение по фандингу');
  for(const reason of fundingReasons(monitor))cardText(panel,'p',reason);
  if(monitor.actions.includes('continue_holding')&&acknowledgedFunding.get(id)!==signature){
   const hold=cardText(panel,'button','Продолжить удержание','secondary');hold.type='button';
   hold.addEventListener('click',()=>{acknowledgedFunding.set(id,signature);cardsSignature='';renderStrategies(row);});
  }
 }
 const details=cardText(panel,'details','');details.dataset.fundingId=id;details.open=expanded.has(id);
 cardText(details,'summary','Подробнее о фандинге и расходах');
 cardText(details,'p',`На старте: ${usd(monitor.start_usd_hr)}/ч · Сейчас при том же объёме: ${usd(monitor.current_usd_hr)}/ч · На фактическую позицию: ${usd(monitor.held_usd_hr)}/ч.`);
 cardText(details,'p',`Сценарий на 4 дня при стартовых ставках: ${usd(monitor.f4_start_usd)} · Бюджет расходов (30% положительного сценария): ${usd(monitor.budget_usd)}.`);
 cardText(details,'p',`Среднее за час: ${usd(monitor.average_1h_usd_hr)}/ч · Покрытие: ${Math.floor(monitor.coverage_seconds/60)} из 60 мин.`);
 cardText(details,'p',`${monitor.fees_complete?'Уплаченные комиссии':'Подтверждённая часть комиссий'}: ${usd(monitor.paid_fees_known_usd)}.`);
}
 function updateStrategyQuotes(row){
  for(const card of $('strategy-list').children){
   const run=strategyRun(row,card.dataset.strategyId);
   const exitProgress=card.querySelector('.strategy-exit-progress');
   if(exitProgress)exitProgress.textContent=targetExitProgress(run.state.exit,run.running);
   const field=card.querySelector('.strategy-entry-spread');
   if(!field)continue;
   const state=run.state;
   const sources=card.querySelector('.strategy-market-sources');
   if(sources)sources.textContent=bookSourceText(state?.market_data);
   const check=state?.entry_check;
   const policy=(state?.intent??row.strategies?.find(item=>item.id===card.dataset.strategyId)?.intent)?.stepwise;
   const threshold=check?.minimum_bps??policy?.entry_target_bps??state?.active_entry_min_bps??policy?.buffer_bps??0;
   const fresh=check?.spread_bps!=null&&Date.now()/1000<=check.fresh_until;
    const displayed=check?.spread_bps??check?.last_spread_bps;
    const previous=!fresh&&displayed!=null;
    field.textContent=`Спред на графике: ${displayed==null?'—':percentNumber(displayed,4,'exceptZero')+'%'}`;
    field.classList.toggle('muted',previous);
    field.title=previous?'Последний расчёт по свежим стаканам. Новых данных пока нет.':displayed==null?'Ещё нет расчёта':'';
    card.querySelector('.strategy-entry-target').textContent=`Цель входа: ≥ ${percentNumber(threshold,4,'exceptZero')}%`;
    const maker=card.querySelector('.strategy-maker-spread');
    if(maker){
     const available=fresh&&state.phase==='PRIMARY_PENDING'&&check.maker_spread_bps!=null;
     maker.textContent=`Спред лимитки с хеджем: ${available?percentNumber(check.maker_spread_bps,4,'exceptZero')+'%':'—'}`;
     maker.title='По цене выставленной лимитки и встречной глубине на весь шаг, до комиссий';
    }
  }
 }
 function renderStrategies(row){
  const rows=row.strategies||[];
  const seriesChild=row.points_series?.running?row.points_series.strategy_id:null;
  const signature=JSON.stringify([seriesChild,row.points_series?.running,row.convergence_runs?.length,rows.map(({observed_at,...strategy})=>{
   const {state,running,last_error}=strategyRun(row,strategy.id);
   return [strategy,running,last_error,state?.fills,hedgeNotice(state,running),
    state?.phase,state?.entry_attempt,state?.entry_deadline,Date.now()/1000>=state?.entry_deadline,state?.accepted_quantity,
    state?.exit?.fills,state?.exit?.status,state?.exit?.active_min_spread_bps,state?.funding_monitor,state?.execution_timing];
  }),monitoredStrategy(row),positionFunding?.funding_usdc]);
  $('new-strategy').disabled=!convergenceAccounts.length||(!row.strategy_runs&&Boolean(row.state||row.running));
  if(signature===cardsSignature){updateStrategyQuotes(row);return;}cardsSignature=signature;
 const out=$('strategy-list');
 const cards=new Map(Array.from(out.children,card=>[card.dataset.cardId,card]));
 const currentIds=new Set(rows.map(s=>s.card_id??s.id));
 const expandedCards=new Set(Array.from(out.querySelectorAll('details[data-strategy-id][open]'),
  el=>el.closest('article').dataset.cardId));
 const expandedFunding=new Set(Array.from(out.querySelectorAll('details[data-funding-id][open]'),el=>el.dataset.fundingId));
 for(const [id,card] of cards)if(!currentIds.has(id))card.remove();
  if(!rows.length){out.textContent=row.convergence_runs?.length?'':'Стратегий пока нет. Соберите первую стратегию.';return;}
 if(!out.children.length)out.replaceChildren();
  rows.forEach(strategy=>{
   const run=strategyRun(row,strategy.id);
   const cardId=strategy.card_id??strategy.id;
   const card=cards.get(cardId)??document.createElement('article');
   card.replaceChildren();card.className='strategy-card';card.dataset.strategyId=strategy.id;card.dataset.cardId=cardId;
   const monitored=monitoredStrategy(row)===strategy.id;
   strategyOverview(card,strategy,run.state,run.running,monitored);
   renderFundingMonitor(card,strategy,run,row,expandedFunding);
   if(run.last_error&&!run.running){
   const error=document.createElement('p');error.setAttribute('role','alert');
    error.textContent='Ошибка: '+liveErrorText(Error(run.last_error));card.append(error);
  }
  const actions=document.createElement('div');actions.className='actions';
  if(!monitored&&Number(run.state?.hedge_filled)>0&&['ENTRY_PAUSED','COMPLETED_CONFIRMED'].includes(strategy.status)){
   const watch=cardText(actions,'button','Наблюдать позицию','secondary');watch.type='button';
    watch.addEventListener('click',()=>{monitoredId=strategy.card_id??strategy.id;renderStrategies(row);syncPositionBooks(row);});
  }
   const managed=seriesChild===strategy.id||strategy.transitioning;
   for(const [decision,label] of Object.entries(managed?{}:entryDecisionLabels(run.state))){
   const button=cardText(actions,'button',label);button.type='button';button.disabled=run.running;
   button.addEventListener('click',()=>action(actions,()=>client.mutate('entry-decision',{
    strategy_id:strategy.id,attempt:run.state.entry_attempt,decision
   }),{errorText:liveErrorText}));
  }
  const leverage=strategy.intent.stepwise?.leverage;
  if(leverage){
   const label=document.createElement('p');label.textContent='Выбранное плечо обеих ног: ×'+leverage;card.append(label);
    const inspect=document.createElement('button');inspect.type='button';inspect.className='secondary';inspect.textContent='Посмотреть плечо на биржах';inspect.disabled=run.running;
   inspect.addEventListener('click',async()=>{
    inspect.disabled=true;
    try {const data=await client.mutate('inspect-leverage',{strategy_id:strategy.id});
     label.textContent='Выбрано ×'+leverage+' · '+data.legs.map((l,n)=>(n?'Вторая':'Первая')+': сейчас ×'+Number(l.current).toFixed(2)+' (макс. ×'+Number(l.maximum)+')').join(' · ');
    }catch(error){label.textContent=liveErrorText(error);}finally{inspect.disabled=false;}
   });actions.append(inspect);
  }
   const active=run.running&&(!run.state?.intent?.id||run.state.intent.id===strategy.id);
  if(strategy.status==='COMPLETED_CONFIRMED' && strategy.intent.stepwise?.mode==='DN_PRIVATE_INDEPENDENT_V1'){
    const exit=run.state?.exit;
   if(exit){
    const progress=document.createElement('p');
      progress.textContent=`Выход: ${exit.status==='COMPLETED_CONFIRMED'?'обе ноги закрыты':statusText(exit.status,{running:run.running,policy:strategy.intent.stepwise})} · закрыто ${exit.primary_filled} / ${exit.hedge_filled}`;
    if(exit.entry_basis&&exit.status!=='COMPLETED_CONFIRMED')progress.textContent+=` · порог вход + выход: ${spreadPercent(exit.active_min_spread_bps??exit.min_spread_bps)}`;
    card.append(progress);
   }
    if(!managed&&!run.running&&canExit(row,strategy.id)){
     const button=document.createElement('button');
     button.textContent=exit?'Продолжить закрытие':evedexPair(row,strategy.id)?'Закрыть пару по рынку':run.state.funding_monitor?.warnings?.length?'Начать выход':'Выйти из стратегии';button.type='button';
     button.addEventListener('click',()=>{clearSecrets();exitFlow.open(strategy.id);});
     actions.append(button);
   }
  }
   const live=document.createElement('button');live.type='button';live.textContent=active?'Остановить':'Запустить';live.disabled=Boolean(run.running&&!active);
   if(managed||(!active && ['COMPLETED_CONFIRMED','ENTRY_PAUSED','ENTRY_FINISHED'].includes(strategy.status)))live.hidden=true;
   const seriesBusy=row.points_series?.running&&strategy.points_cycle?.series_id===row.points_series.id;
   if(!run.running&&!managed&&!seriesBusy){
    const edit=cardText(actions,'button','Редактировать','secondary');edit.type='button';
    edit.addEventListener('click',()=>openStrategyForm(strategy,true));
    const restart=cardText(actions,'button','Перезапустить');restart.type='button';
    restart.disabled=Boolean(run.state&&strategy.status!=='ENTRY_FINISHED'&&run.state.exit?.status!=='COMPLETED_CONFIRMED');
    if(restart.disabled)restart.title='Сначала завершите текущую операцию: позиции или заявки могут оставаться открытыми.';
    restart.addEventListener('click',()=>openStrategyForm(strategy));
    if(strategy.restart_settings){
     cardText(card,'small','Сохранены параметры следующего запуска.');
     if(!run.state)live.hidden=true;
    }
   }
   live.addEventListener('click',()=>{if(active)action(actions,()=>row.strategy_runs?client.mutate('stop-strategy',{strategy_id:strategy.id}):client.mutate('lock',{}),{errorText:liveErrorText});else{clearSecrets();deleteFlow.reset();launchFlow.open(strategy.id);}});
    const remove=document.createElement('button');remove.type='button';remove.className='secondary';remove.textContent='Удалить';remove.disabled=managed||Boolean(run.running);remove.addEventListener('click',()=>{clearSecrets();launchFlow.reset();deleteFlow.open(strategy.id);});
  actions.append(live,remove);card.append(actions);
  const details=cardText(card,'details','');
  details.dataset.strategyId=strategy.id;details.open=expandedCards.has(cardId);
  const fills=[];
   if(run.state?.intent?.id===strategy.id){
    for(const [stage,state] of [['Вход',run.state],['Выход',run.state.exit]]){
    for(const [leg,trades] of Object.entries(state?.fills||{})){
     const deployment=strategy.legs[leg==='primary'?0:1]?.deployment;
     const venue=venues.find(v=>v[0]===deployment)?.[1]||deployment;
     for(const trade of trades)fills.push([stage,venue,trade.quantity,trade.price,trade.fee==null?'—':feeText(trade.fee,trade.fee_currency)]);
    }
   }
  }
  cardText(details,'summary',`Детали сделок и комиссий · ${fills.length}`);
  if(card.querySelector('.strategy-entry-spread'))cardText(details,'p','','strategy-market-sources');
  if(fills.length)details.append(textTable(['Этап','Биржа','Объём','Цена','Комиссия'],fills));
  else cardText(details,'p','Подтверждённых сделок пока нет.');
  const timing=run.state?.execution_timing;
  if(timing){
   cardText(details,'h3',`Измерения входа · шаг ${timing.step+1}`);
   details.append(textTable(['Интервал по наблюдениям сервера','мс'],[
    [timing.receipt_basis==='latest_book_receipt'?'Приём котировки → сигнал':'Чтение снимка → сигнал',timing.receipt_to_signal_ms],
    ['Сигнал → отправка maker',timing.signal_to_submit_ms],['Отправка maker → ACK',timing.submit_to_ack_ms],
    ['Первый fill maker → отправка хеджа',timing.first_fill_observed_to_hedge_submit_ms],
    ['Первый fill maker → полный хедж',timing.first_fill_observed_to_full_hedge_observed_ms],
    ['Перепроверка стаканов signer · maker',timing.maker_signer_book_checks_ms],
    ['Перепроверка стаканов signer · первый хедж',timing.first_hedge_signer_book_checks_ms]
   ]));
  }
   if(!card.parentNode)out.append(card);
  });
  updateStrategyClocks();
  updateStrategyQuotes(row);
 }
 function render(row){
   setConvergenceStatus(row);
   const series=row.points_series;
   $('points-series-status').hidden=!series;
   if(series){
    const phases={STARTING:'Подготовка',OPENING:'Вход',HOLDING:'Удержание',CLOSING:'Выход',PAUSE:'Пауза',DONE:'Все циклы завершены',STOPPED:'Остановлена',ATTENTION:'Остановлена: проверьте карточку последней стратегии'};
    const until=series.deadline?` до ${new Date(series.deadline*1000).toLocaleTimeString('ru-RU')}`:'';
     $('points-progress').textContent=`Цикл ${series.cycle} из ${series.schedule.cycles} · ${series.pairs[series.pair]?.join(' / ')??''} · ${phases[series.phase]}${until}`;
     if(series.phase==='ATTENTION'&&series.reason==='lighter_nonce_conflict')
       $('points-progress').textContent+=' · Lighter: номер транзакции занят. Нужна сверка истории ключа.';
    $('points-stop').hidden=!series.running;
    $('points-stop').dataset.id=series.id;
   }
   launchFlow.update(row);deleteFlow.update(row);exitFlow.update(row);
  const runs=Object.values(row.strategy_runs??{primary:row});
  observedCaps=[row,...runs].flatMap(run=>(run.fee_rate_caps||[]).flatMap((cap,n)=>
   cap==null?[]:[{identity:run.connections?.[n],cap}]));
  memoryCustody=row.memory_custody===true;
  vaultReadiness=Array.isArray(row.vaults)?row.vaults:[];
  if(row.connections)renderConnections(row.connections.map((identity,n)=>vaultReadiness[n]?.configured===true?identity:null),true,row.connection_catalog,
   {running:runs.some(run=>run.running),used:runs.flatMap(run=>run.connections??[]),locked:row.locked_connections});
 renderStrategies(row);
  if(linkedPair&&client.authenticated&&!$('new-strategy').disabled&&!document.querySelector('dialog[open]')){
   formPair=linkedPair;linkedPair=null;
   root.history.replaceState(null,'',root.location.pathname+root.location.search);
   targetFields.farm_mode.value='convergence';
   openStrategyForm();
  }
 syncPositionBooks(row);
 $('raw-state').textContent=JSON.stringify(row.state?{intent_id:row.state.intent?.id,status:row.state.status,phase:row.state.phase,orders:row.state.orders,fills:row.state.fills,journal:row.state.journal,failure:row.state.failure}:null,null,2);
 $('summary').textContent=(row.running?'Работает':'Заблокировано')+' · '+(row.trading_enabled?'торговля разрешена':'торговля запрещена')+' · '+(row.checked?'аккаунты проверены':'нужна свежая проверка');
 $('entry-cost-status').textContent=entryCostText(row);
 $('vault-state').textContent=(row.vaults||[]).map((v,n)=>(n?'Вторая биржа':'Первая биржа')+': '+(v.configured?'ключ зашифрован':'ключ не настроен')).join(' · ');
 const out=$('ledger');out.replaceChildren();const s=row.state;
 if(!s){out.textContent='Нет сохранённой задачи. Здесь появятся подтверждённые сделки, комиссии и журнал.';return;}
  const title=document.createElement('h3');title.textContent=strategyName(s.intent?.id)+' · '+statusText(s.status,{policy:s.intent?.stepwise});out.append(title);
 const p=document.createElement('p');p.textContent='Исполнено на первой: '+s.primary_filled+' · на второй: '+s.hedge_filled+' · Разница исполненных количеств (не оценка риска) '+s.residual_base+' · Комиссии: '+(Object.entries(s.fees_by_currency||{}).map(([currency,value])=>feeText(value,currency)).join(', ')||'нет итоговых данных');out.append(p);
 if(s.exit){
  const h=document.createElement('h3');h.textContent='Выход · подтверждённые исполнения';out.append(h);
  const rows=Object.entries(s.exit.analytics).map(([leg,a])=>[leg==='primary'?'Первая':'Вторая',a.quantity,a.average_price,
   Object.entries(a.fees_by_currency||{}).map(([currency,value])=>feeText(value,currency)).join(', ')||'нет итоговых данных']);
  out.append(textTable(['Биржа','Закрыто','Средняя цена','Комиссии'],rows));
 }
 if(s.last_hedge_measurement){const m=s.last_hedge_measurement,line=document.createElement('p');line.textContent='Последний хедж: от исполнения первой ноги до исполнения второй — '+(m.fill_to_fill_ms==null?'нет биржевого времени':m.fill_to_fill_ms+' мс')+' · VWAP хеджа при постановке / перед отправкой / исполнение: '+[m.entry_quote,m.before_submit,m.execution].join(' / ');out.append(line);}
 const stepwise=stepwiseSummary(s);if(stepwise){const info=document.createElement('p');info.id='stepwise-progress';info.textContent=stepwise;out.append(info);}
 if(s.farming){
  const f=s.farming,info=document.createElement('p');info.id='farming-progress';
  const phases={OPENING:'Открытие',HOLDING:'Удержание',CLOSING_PRIMARY:'Закрытие первой ноги',CLOSING_HEDGE:'Закрытие второй ноги',DELAY:'Пауза между циклами',DONE:'Обе ноги закрыты'};
  info.textContent='Автоматические циклы · '+(phases[s.phase]||'Нужна сверка')+' · Цикл '+f.cycle+' / '+f.policy.max_cycles+' · Резерв оборота '+f.turnover_reserved+' / '+f.policy.max_turnover;
  const deadline=s.phase==='HOLDING'?f.hold_deadline:s.phase==='DELAY'?f.delay_deadline:null;
  if(deadline!=null)info.textContent+=' · Сохранённый срок: '+new Date(deadline*1000).toLocaleString('ru-RU');out.append(info);
  const closes=Object.entries(f.close_fills||{}).flatMap(([leg,rows])=>rows.map(r=>[leg==='primary'?'Первая биржа':'Вторая биржа',r.quantity,r.price,r.fee==null?'нет данных':feeText(r.fee,r.fee_currency)]));
  if(closes.length){const h=document.createElement('h3');h.textContent='Подтверждённые сделки закрытия';out.append(h,textTable(['Биржа','Количество','Цена','Комиссия'],closes));}
 }
 const stamp=document.createElement('p');stamp.className='muted';stamp.textContent='Сохранённое наблюдение: '+(s.observed_at==null?'время неизвестно':new Date(s.observed_at*1000).toLocaleString('ru-RU'))+'. Это не текущая связь с биржей.';out.append(stamp);
 const analytics=document.createElement('div');analytics.className='pair';
 for(const label of ['primary','hedge']){
  const a=s.analytics?.[label],panel=document.createElement('article');panel.className='strategy-card';
  const h=document.createElement('h3');h.textContent=(label==='primary'?'Первая биржа':'Вторая биржа')+' · исполненные сделки';panel.append(h);
  const p=document.createElement('p');p.textContent='Средняя цена: '+(a?.average_price??'нет данных')+' · Исполненный объём: '+(a?.quantity??'нет данных');panel.append(p);
  const fee=document.createElement('p');fee.textContent='Уплаченные комиссии: '+(a?.fees_by_currency?Object.entries(a.fees_by_currency).map(([currency,value])=>feeText(value,currency)).join(' / '):'нет данных');panel.append(fee);
  const pnl=document.createElement('p');pnl.textContent='Прибыль: не рассчитана · Платежи финансирования: нет данных, не включены';panel.append(pnl);analytics.append(panel);
 }
 out.append(analytics);
 const fills=Object.entries(s.fills||{}).flatMap(([leg,rows])=>rows.map(f=>[leg==='primary'?'Первая биржа':'Вторая биржа',f.quantity,f.price,f.executed_at==null?'нет данных':new Date(f.executed_at*1000).toLocaleString('ru-RU'),f.fee==null?'нет данных':feeText(f.fee,f.fee_currency)]));
 out.append(textTable(['Биржа','Количество','Цена','Время сделки (биржа)','Комиссия'],fills));
 const missingTime=document.createElement('p');missingTime.className='muted';missingTime.textContent='Если биржа не передала время сделки, показано «нет данных». Время событий ниже — время наблюдения, не исполнения.';out.append(missingTime);
 const historyEvents = {
  entry_deadline_paused:'Час входа истёк. Новые лимитки ждут вашего решения.',
  entry_deadline_recovered:'Срок входа восстановлен по сохранённой истории.',
  entry_decision_continue:'Вы продолжили набор. Начался новый час ожидания.',
  entry_decision_accept:'Вы приняли текущий захеджированный объём для удержания.',
  entry_decision_finish:'Вы завершили попытку без позиции.',
  rejected_cloid_retry_read_only: 'Проверяем отклонённую лимитку по прежнему клиентскому ID.',
  maker_absent_after_rejection: 'Биржа отклонила постановку. Открытых заявок нет; можно заново рассчитать шаг.',
   maker_error_lookup_read_only: 'После ошибки постановки проверяем прежнюю заявку по ID. Дубликат не отправлен.',
   maker_ack_reconciliation_pending: 'Биржа приняла лимитку, но не показывает её статус. Бот продолжает сверку открытых заявок и сделок.',
  maker_submit_outcome_pending_verification: 'Ответ на постановку неоднозначен. Проверяем статус прежней заявки и её сделки.',
  order_found_by_ack_id: 'Ордер найден по биржевому ID после пропуска по клиентскому ID.',
  order_lookup_retry_read_only: 'Ордер пока не виден по обоим ID; повторяем только чтение статуса.',
  unknown_both_ids: 'Ордер не найден по клиентскому и биржевому ID. Новая заявка не отправлена.',
  unknown_cloid_after_ack: 'Биржа выдала ID заявки, но orderStatus по клиентскому ID вернул unknownOid. Исполнение не установлено; повтор не отправлен.',
  unknown_cloid: 'Запрос orderStatus по клиентскому ID вернул unknownOid. Исполнение не установлено; повтор не отправлен.',
  waiting_entry_books: 'Нет ответа с публичного рынка. Заявка не отправлена; бот повторит проверку.',
  maker_requote_before_send: 'Цена изменилась до отправки лимитки. Бот проверяет спред заново.',
  maker_hedge_edge_lost: 'Запрошена отмена: хедж уже невыгоден или нет свежей глубины на весь шаг.',
  maker_resting: 'Биржа подтвердила размещение лимитки.',
   maker_cancel_requested: 'Запрошена отмена остатка. Новая заявка ждёт подтверждения.',
   maker_partial_cancel_requested: 'Первая лимитка частично исполнена. Запрошена отмена остатка; бот сверит все сделки после отмены.',
  maker_closed_verified: 'Ордер закрыт. Исполненный объём сверен с историей сделок.',
  maker_zero_confirmed_requote: 'Сделок не было. Стратегия заново проверяет спред.',
  maker_rejection_pending_verification: 'Биржа отклонила лимитку. Бот проверяет причину и сделки перед возможной заменой.',
   ...hedgeStops,
   hedge_attempt_settled: 'Исход встречной IOC подтверждён: объём заявки сверен со сделками.',
   hedge_reconciliation_pending: 'Исход встречной IOC ещё не подтверждён. Бот проверяет прежнюю заявку и сделки.',
  primary_canceled_slippage: 'Первая биржа отменила заявку: превышено допустимое проскальзывание. Исполненный объём сверяется отдельно.',
  hedge_canceled_slippage: 'Вторая биржа отменила встречную заявку: превышено допустимое проскальзывание. Исполненный объём сверяется отдельно.',
  primary_awaiting_trade_history: 'Первая биржа сообщает о полном исполнении. Ожидаем все сделки перед отправкой встречной заявки.',
  primary_trade_history_incomplete: 'В истории первой биржи не подтверждён весь объём. Встречная заявка не отправлена; требуется ручная сверка.',
 };
 cardText(out,'h3','Последние 10 событий');
 out.append(textTable(['№','Время','Событие'],(s.journal||[]).slice(-10).reverse().map(e=>[e.sequence,new Date(e.at*1000).toLocaleTimeString('ru-RU'),historyEvents[e.event]||eventText(e.event)])));
}
function renderAccounts(row){
 const out=$('accounts');out.replaceChildren();
 (row.accounts||[]).forEach((a,n)=>{
  const h=document.createElement('h3');h.textContent=(n?'Вторая биржа':'Первая биржа')+' · регистрация '+(a.registration_valid?'подтверждена':'не подтверждена')+' · открытых ордеров: '+a.open_order_count;out.append(h);
  if(a.leverage){const p=document.createElement('p');p.textContent='Плечо: сейчас ×'+a.leverage.current+' · выбрано ×'+a.leverage.target+' · максимум ×'+a.leverage.maximum;out.append(p);}
  if(a.positions.length)out.append(textTable(['Фактическая позиция','Количество'],a.positions.map(p=>[p.symbol,p.quantity])));
  else {const p=document.createElement('p');p.textContent='Фактических позиций нет.';out.append(p);}
 });
 const time=document.createElement('p');time.className='muted';time.textContent='Проверка без торговли: '+new Date().toLocaleString('ru-RU')+'. Доступ к обоим ключам закрыт после чтения.';out.append(time);
}
async function poll(){
 const epoch=uiEpoch;
 try {const row=await client.status();if(epoch===uiEpoch){render(row);refreshCostPanels();}}catch(error){if(error.message!=='STALE'&&client.authenticated)$('message').textContent='Не удалось обновить статус. Проверьте соединение.';}
 if(epoch===uiEpoch&&client.authenticated)timer=setTimeout(poll,2000);
}
async function action(form,fn,{message=$('message'),errorText=null,onError=()=>{}}={}){
 const epoch=uiEpoch;const buttons=form.querySelectorAll('button');buttons.forEach(b=>b.disabled=true);message.textContent='Выполняется…';
  try{const result=await fn();if(epoch===uiEpoch){if(result?.mode)render(result);message.textContent='';}}
 catch(error){if(error.message!=='STALE'&&epoch===uiEpoch){message.textContent=errorText?errorText(error):error.message==='RATE_LIMITED'?'Слишком часто. Подождите минуту.':'Операция отклонена. Проверьте поля и доступ. Секреты не выводятся.';onError(error);}}
 finally{form.querySelectorAll('input[type=password]').forEach(el=>el.value='');buttons.forEach(b=>b.disabled=false);}
}
$('login').addEventListener('submit',event=>{
 event.preventDefault();const data=take(event.currentTarget);
 action(event.currentTarget,async()=>{await client.login(data.password);poll();});
});
$('logout').addEventListener('click',async()=>{
 clearSecrets();await logoutAndRefresh(client,()=>{gate(false);$('message').textContent='Связь потеряна. Backend может продолжать работу. Войдите снова и проверьте статус; для остановки нажмите «Остановить».';});
});
for(let n=0;n<2;n++)$('retry-markets-'+n).addEventListener('click',()=>loadLeg(n));
$('config').elements.side.addEventListener('change',changeMaker);
function paintPointsPairs(){
 $('points-pairs').replaceChildren(...queuedPairs.map((pair,index)=>{
  const row=document.createElement('li');
  row.textContent=pair.map(m=>m.symbol).join(' / ')+' ';
  const remove=document.createElement('button');remove.type='button';remove.className='secondary';remove.textContent='Убрать';
  remove.addEventListener('click',()=>{queuedPairs.splice(index,1);paintPointsPairs();});
  row.append(remove);return row;
 }));
 $('create-flat-confirmed').checked=false;
 updateCreateButton();
}
function clearPointsPairs(){queuedPairs.length=0;paintPointsPairs();}
for(const select of [...connectionSelects,targetFields.side])select.addEventListener('change',clearPointsPairs);
$('points-add-pair').addEventListener('click',()=>{
 const pair=marketRows.map((rows,n)=>rows.find(m=>m.supported&&m.symbol===$('pair-select-'+n).value));
 if(!pair.every(Boolean)||queuedPairs.length>=5||queuedPairs.some(p=>p.every((m,n)=>m.asset_id===pair[n].asset_id))){
  $('config-message').textContent='Выберите новую пару на обеих биржах. В очереди может быть до пяти пар.';return;
 }
 queuedPairs.push(pair);$('config-message').textContent='';paintPointsPairs();
});
$('points-stop').addEventListener('click',()=>action($('points-series-status'),()=>client.mutate('stop-strategy',{strategy_id:$('points-stop').dataset.id}),{errorText:liveErrorText}));
function updatePointsSchedule(){
 const cycles=targetFields.farm_mode.value==='points'&&targetFields.exit_mode.value==='cycles';
 $('points-schedule').disabled=!cycles;$('points-schedule').hidden=!cycles;
}
targetFields.exit_mode.addEventListener('change',updatePointsSchedule);
const fundingTiming=$('strategy-timing').textContent;
targetFields.farm_mode.addEventListener('change',()=>{
 const convergence=targetFields.farm_mode.value==='convergence';
 const wasConvergence=!$('convergence-fields').hidden;
 $('convergence-fields').hidden=$('convergence-fields').disabled=!convergence;
 $('farm-fields').hidden=$('farm-fields').disabled=convergence;
 const consent=$('create-flat-confirmed');
 consent.checked=false;
 consent.closest('label').hidden=consent.disabled=saveSettingsOnly;
 $('strategy-timing').hidden=convergence;
 $('config-message').textContent='';$('config-connections').hidden=true;
 if(convergence){
  $('save-config').textContent='Создать и запустить';
  stream.setActive(false);refreshPairHistory();fillConvergenceForm();return;
 }
 if(wasConvergence){
  convergenceVersion++;
  $('save-config').textContent=saveSettingsOnly?'Сохранить параметры':editSource?'Подтвердить перезапуск':'Создать и запустить';
  if($('strategy-modal').open){
   stream.setVisible(!document.hidden);stream.setActive(true);
   loadLeg(0);loadLeg(1);
  }
 }
 const points=targetFields.farm_mode.value==='points';
 updateFormCost();
 $('points-auto').hidden=!points;$('points-auto').disabled=!points;
 targetFields.exit_mode.value=points?'cycles':'manual';
 updatePointsSchedule();clearPointsPairs();labelLegs();
 $('spread-targets').hidden=points;
 for(const [,field] of graphTargets)field.disabled=points;
 $('strategy-timing').textContent=points?'Вход и выход без ожидания спреда: лимитка на первой бирже, хедж исполненного объёма по рынку на второй.':fundingTiming;
 $('create-flat-confirmed').checked=false;
 invalidate();
 refreshPairHistory();
});
function previewDollars(name){
 const value=$('config').elements[name].value.trim().replace(',','.');
 return value.length<=48&&/^(?:\d+(?:\.\d{1,18})?|\.\d{1,18})$/.test(value)&&Number(value)>0?shiftDecimal(value,0):null;
}
function renderSizing(sizing){
 const status=$('entry-sizing-status');
 const messages={
   below_minimum:'Общий объём ниже минимума одной из бирж.',
   missing_order_usd:'Укажи размер заявки в долларах и проверь пару ещё раз.',
   order_above_total:'Размер заявки больше общего объёма.',
   order_below_minimum:'Размер заявки ниже минимума одной из бирж.',
   remainder_below_minimum:'Последняя заявка меньше минимума. Измени общий объём или размер заявки.'
 };
 status.hidden=sizing?.status==='ready';
 status.textContent=status.hidden?'':messages[sizing?.status]||'Укажи общий объём в долларах.';
}
function updateEntryPreviewAge(){
 const snapshot=quoteData?.round_trip;
 if(snapshot?.status!=='ready')return;
 const at=new Date(snapshot.observed_at*1000);
 const stale=Date.now()-at.getTime()>15000;
 $('entry-preview-status').textContent=stale
  ?'Снимок устарел · проверь пару ещё раз'
  :`Снимок на ${at.toLocaleTimeString('ru-RU')}`;
}
function renderGraphEstimate(){
  const estimate=$('pair-spread-estimate'),fields=$('config').elements;
  estimate.hidden=fields.farm_mode.value==='points';
  if(estimate.hidden)return;
 const target=parseHistoryTarget(fields.history_entry_pct.value);
 const amount=spreadDollars(previewDollars('notional_usd'),target);
 let text=amount===null?'Разница по спреду входа: —':
   `Разница при спреде входа ${spreadPercent(target*100)}: ${dollars(amount,2)}`;
 const exit=parseHistoryTarget(fields.history_exit_pct.value);
 if(target!==null&&exit!==null&&spreadCostPct!==null&&target-exit+1e-12<spreadCostPct){
   text+=` · ход ${spreadPercent((target-exit)*100)}, комиссии с запасом ≈ ${spreadPercent(spreadCostPct*100)}`;
 }
 if(estimate.textContent!==text)estimate.textContent=text;
}
function renderEntryPreview(){
 renderGraphEstimate();
 const host=$('entry-preview-result'),status=$('entry-preview-status');
 host.replaceChildren();
 $('entry-preview-prices').textContent='';
 const snapshot=quoteData?.round_trip;
 if(!snapshot){
   status.textContent=previewDollars('notional_usd')?'Нажми «Проверить пару».':'Укажи общий объём и проверь пару.';
  return;
 }
 if(snapshot.status!=='ready'){
  status.textContent=snapshot.status==='insufficient_depth'
    ?'Не хватает глубины на весь объём.'
    :'Нет свежих стаканов. Проверь пару ещё раз.';
  return;
 }
 updateEntryPreviewAge();
 const result=entryPreviewEconomics(snapshot,values($('config')));
 const lines=[
   ['Вход по стаканам',spreadPercent(result.executableSpread*100)],
   ['Открыть и сразу закрыть',`${dollars(result.current)} до комиссий`]
 ];
 if(result.scenario!==null){
   const fundingNote=result.scenarioWithFunding===null?'':' с фандингом,';
   lines.push(['Выход по цели',`${dollars(result.scenarioWithFunding??result.scenario)}${fundingNote} до комиссий`]);
 }
 if(result.meetsThreshold!==null)lines.push(['Порог по средним ценам стаканов',result.meetsThreshold?'Достигнут':'Не достигнут']);
 const metrics=document.createElement('dl');
 for(const [label,value] of lines){
  const row=document.createElement('div');
  cardText(row,'dt',label);cardText(row,'dd',value);
  metrics.append(row);
 }
 host.append(metrics);
 $('entry-preview-prices').textContent=`Спред по средним ценам: ${spreadPercent(result.spread*100)}. Вход: лонг ${snapshot.long.entry}, шорт ${snapshot.short.entry}. Выход сразу: лонг ${snapshot.long.close}, шорт ${snapshot.short.close}.`;
}
for(const name of ['notional_usd','order_notional_usd'])$('config').elements[name].addEventListener('input',()=>invalidate());
for(const [,field] of graphTargets){
 field.addEventListener('input',()=>{
   manualTargets.add(field);
   updateCreateButton();
   field.setCustomValidity(parseHistoryTarget(field.value)===null?'Цель должна быть больше −100% и меньше +100%.':'');
   paintGraphSpread();
   renderEntryPreview();
 });
}
setInterval(()=>{
 if(!$('strategy-modal').open)return;
 if($('entry-round-trip').open)updateEntryPreviewAge();
},1000);
renderEntryPreview();
 async function refreshSizing(){
  const generation=marketGeneration,epoch=uiEpoch,common=values($('config'));
  const total=previewDollars('notional_usd'),order=previewDollars('order_notional_usd');
  const amounts=total?{preview_notional:total,...(order?{order_notional:order}:{})}:{};
  const row=await client.mutate('quote',{...deploymentPair(),primary_symbol:$('pair-select-0').value,hedge_symbol:$('pair-select-1').value,side:common.side,offset_pct:'0',protection_bps:'50',...amounts});
   if(generation!==marketGeneration||epoch!==uiEpoch||!$('strategy-modal').open)throw Error('STALE');
    quoteData=row;
   renderSizing(row.sizing);
   renderCurrentPairSpread();
   paintGraphSpread();
   if(row.round_trip)$('entry-round-trip').open=true;
   renderEntryPreview();
   $('quote-status').textContent='Пара проверена · '+new Date(row.observed_at*1000).toLocaleTimeString('ru-RU')+'. Цены исполнения определяются заново для каждого шага.';
   return row;
 }
 $('quote').addEventListener('click',async()=>{
  invalidate();$('quote-status').textContent='Проверка публичного рынка…';$('quote').disabled=true;
  try{await refreshSizing();}
  catch(error){if(error.message!=='STALE')$('quote-status').textContent='Свежие цены недоступны или пара не поддерживается. Исполнение не подготовлено.';}
 finally{$('quote').disabled=false;}
});
$('config').addEventListener('input',updateCreateButton);
$('config').addEventListener('change',updateCreateButton);
$('config').addEventListener('submit',async event=>{
 event.preventDefault();
 const form=event.currentTarget,dialog=$('strategy-modal'),epoch=uiEpoch;
 if(createPending||!dialog.open||!client.authenticated||!targetsReady())return;
 const common=values(form);
 const confirmed=$('create-flat-confirmed').checked,draft=draftGeneration,markets=marketGeneration;
 const current=()=>epoch===uiEpoch&&draft===draftGeneration&&markets===marketGeneration&&dialog.open&&client.authenticated;
 let configured=false;
 createPending=true;form.inert=true;updateCreateButton();
 try{
  if(common.farm_mode==='convergence'){
   if(!confirmed||!form.reportValidity()||!targetFields.symbol_a.value||!targetFields.symbol_b.value)return;
   const nextRevision=convergenceRevision+1;
   const saved=await saveConvergence();
   if(epoch!==uiEpoch||draft!==draftGeneration||!dialog.open)return;
   if(saved.convergence_draft?.revision!==nextRevision)throw Error('strategy_mismatch');
   convergenceDraft=saved.convergence_draft;convergenceRevision=nextRevision;
   draftId??='div-'+root.crypto.randomUUID().replaceAll('-','');
   const result=await client.mutate('launch-convergence',{strategy_id:draftId,revision:convergenceRevision,positions_flat_confirmed:true});
   if(epoch===uiEpoch&&draft===draftGeneration&&dialog.open){dialog.close();render(result);}
   return;
  }
  if(!saveSettingsOnly&&!confirmed)throw Error('CONSENT_REQUIRED');
  const identities=[0,1].map(n=>validateConnection($(n?'hedge-deployment':'primary-deployment').selectedOptions[0]?.identity||{},n));
  const selectedMarkets=marketRows.map((rows,n)=>rows.find(m=>m.supported&&m.symbol===$('pair-select-'+n).value));
   if(!form.reportValidity())return;
  $('config-message').textContent='Проверка объёма по стаканам…';
  if(common.farm_mode==='points'&&common.exit_mode==='cycles'){
   const schedule=Object.fromEntries(['cycles','hold_min','hold_max','pause_min','pause_max'].map(k=>[k,Number(common[k])]));
   if(schedule.hold_min>schedule.hold_max||schedule.pause_min>schedule.pause_max){
    $('config-message').textContent='Начало диапазона не может быть больше конца.';return;
   }
   const pairs=queuedPairs.length?queuedPairs:[selectedMarkets];
   const configs=[];
   const caps=identities.map(id=>observedCaps.filter(row=>sameConnection(id,row.identity)).map(row=>row.cap).sort(compareFeeCaps)[0]);
   draftId??=(common.label||'points')+'-'+root.crypto.randomUUID();
   for(const pair of pairs){
    const quote=await client.mutate('quote',{...deploymentPair(),primary_symbol:pair[0].symbol,hedge_symbol:pair[1].symbol,
     side:common.side,offset_pct:'0',protection_bps:'50',preview_notional:previewDollars('notional_usd'),order_notional:previewDollars('order_notional_usd')});
    if(!current())return;
    if(quote.sizing?.status!=='ready'){renderSizing(quote.sizing);throw Error('INVALID_STEPWISE');}
    configs.push(buildSimpleConfig({...common,id:draftId,quantity:quote.sizing.quantity,per_order_step:quote.sizing.order_quantity,
     max_notional:'1',max_slippage_bps:'1',lifetime:120,poll_seconds:$('poll-seconds').value},identities,quote,caps,pair));
   }
   const result=saveSettingsOnly
    ?await client.mutate('save-restart',{strategy_id:editSource,configs,schedule})
    :await client.mutate('launch-points',{strategy_id:draftId,configs,schedule,positions_flat_confirmed:true,...(editSource?{restart_of:editSource}:{})});
   if(current()){dialog.close();render(result);}return;
  }
  const quote=await refreshSizing();
  if(!current())return;
  if(quote.sizing?.status!=='ready')throw Error('INVALID_STEPWISE');
  common.quantity=quote.sizing.quantity;common.per_order_step=quote.sizing.order_quantity;
  draftId??=(common.label?common.label+'-':'dn-')+root.crypto.randomUUID();
  common.id=draftId;common.max_notional='1';common.max_slippage_bps='1';common.lifetime='120';common.poll_seconds=$('poll-seconds').value;
  const caps=identities.map(id=>observedCaps.filter(row=>sameConnection(id,row.identity)).map(row=>row.cap).sort(compareFeeCaps)[0]);
  const config=buildSimpleConfig(common,identities,quote,caps,selectedMarkets);
  if(saveSettingsOnly){
   const result=await client.mutate('save-restart',{strategy_id:editSource,configs:[config],schedule:null});
   if(current()){dialog.close();render(result);}return;
  }
  const result=await submitCreated(config,{confirmed,current,restartOf:editSource,onConfigured:()=>{
   configured=true;$('config-message').textContent='Стратегия создана. Проверка аккаунтов и запуск…';
  }});
  if(current()){dialog.close();render(result);}
 }catch(error){
  if(error.message==='STALE'||!current())return;
  if(configured){
   dialog.close();$('message').textContent='Стратегия создана. Проверьте её статус на карточке. '+liveErrorText(error);
  }else{
   $('config-message').textContent=configErrorText(error);
   connectionTarget=['account','signer','api_key_index'].includes(error.field)?{leg:error.leg,field:error.field}:null;
   $('config-connections').hidden=!connectionTarget;
  }
 }finally{createPending=false;form.inert=false;updateCreateButton();}
});
for(let n=0;n<2;n++)$('setup-'+n).addEventListener('submit',async event=>{
 event.preventDefault();const form=event.currentTarget;
 if(!client.authenticated||!$('connection-modal').open||connectionSlot!==n||form.dataset.pending==='true')return;
 const data=take(form),epoch=uiEpoch,modalVersion=connectionModalVersion;
 const deployment=$('connection-deployment-'+n).value,box=$('leg-'+n),version=connectionVersion[n];
 const current=()=>epoch===uiEpoch&&modalVersion===connectionModalVersion&&version===connectionVersion[n]&&$('connection-modal').open&&connectionSlot===n;
 form.dataset.pending='true';const button=form.querySelector('button');button.disabled=true;
 $('connection-message').textContent='Сохранение…';
 try{
     const secret=isUsdtFutures(deployment)?{api_key:data.api_key,api_secret:data.secret}:deployment==='evedex-arbitrum-one'?{owner:data.owner,api_key:data.api_key,oct_private_key:data.secret}:serializeSetupSecret(data,deployment==='extended-mainnet-starknet');
     const credentials={deployment,account:box.querySelector('[name=account]').value,api_key_index:deployment.startsWith('lighter-')?safeInteger(box.querySelector('[name=api_key_index]').value):null,secret,passphrase:data.passphrase};
    const row=await (editedConnection
      ?client.mutate('update-connection',{identity:editedConnection,...credentials})
      :client.mutate('prepare',{leg:null,...credentials}));
  if(epoch!==uiEpoch)return;
  const publish=current();
  render(row);
  if(publish)closeConnection();
  else if(modalVersion===connectionModalVersion&&$('connection-modal').open&&connectionSlot===n)$('connection-message').textContent='Сохранено подключение для исходных данных. Новый черновик не сохранён; закройте окно, чтобы увидеть список.';
  }catch(error){if(current()&&error.message!=='STALE')$('connection-message').textContent=liveErrors[error.message]||'Не удалось сохранить подключение. Проверьте аккаунт, торговый ключ и пароль шифрования (не менее 16 символов). Секреты очищены.';}
 finally{delete form.dataset.pending;button.disabled=false;}
});
$('runtime-unlock').addEventListener('submit',async event=>{
 event.preventDefault();const form=event.currentTarget;
 if(!client.authenticated||!$('connection-migration-modal').open||form.dataset.pending==='true')return;
 const data=take(form),epoch=uiEpoch,version=migrationVersion;
 const current=()=>epoch===uiEpoch&&version===migrationVersion&&$('connection-migration-modal').open;
 form.dataset.pending='true';const button=form.querySelector('button[type=submit]');button.disabled=true;
 const identity=unlockIdentity;
 $('runtime-status').textContent=identity?'Разблокировка…':'Обновление…';
 try{
  const row=identity?await client.mutate('unlock-connection',{identity,passphrase:data.primary_passphrase})
                    :await client.mutate('unlock-runtime',{passphrases:[data.primary_passphrase,data.hedge_passphrase]});
  if(current()){render(row);closeMigration();}
 }
 catch(error){if(current()&&error.message!=='STALE')$('runtime-status').textContent=identity?'Не удалось разблокировать подключение. Проверьте пароль.':'Не удалось обновить подключения. Проверьте прежние пароли. Поля очищены.';}
 finally{if(version===migrationVersion){delete form.dataset.pending;button.disabled=false;}}
});
$('lock').addEventListener('click',()=>action($('lock-form'),()=>client.mutate('lock',{})));
clearSecrets();client.bootstrap().then(()=>{if(client.authenticated)poll();}).catch(()=>{$('message').textContent='Сервер недоступен. Обновите страницу.';});
})(typeof window!=='undefined'?window:globalThis);
