"""Real user controls -> localhost Auth/custody/scoped spawned signer/two steps.
Synthetic fixtures only; Python fence and browser HTTP/WS denial are mandatory.
"""
import json,os,sqlite3,tempfile,threading,time
from pathlib import Path
from decimal import Decimal as D
from unittest.mock import patch
from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from funding_collector.web_auth import initialize_owner
from tests_fc.stepwise_probe import factory,reader
from tests_fc.test_supervised import config,KEYS,PASSWORD
from tests_fc.test_live_markets import adapters
from playwright.sync_api import sync_playwright,expect
OUT=Path(os.environ['MARKET_BROWSER_OUT'])
def main():
 OUT.mkdir(parents=True,exist_ok=True);requests=[];errors=[];checks=[]
 def service(root):return LiveService(root,session_factory=lambda v,s:SignerSession(v,s,factory=factory),public_reader=reader)
 with tempfile.TemporaryDirectory(prefix='synthetic-',dir=OUT) as temp,patch('funding_collector.live_markets.public_adapter',adapters):
  root=Path(temp)/'private';initialize_owner(root,'synthetic-owner-password');server=make_server(root,port=0,service_factory=service)
  thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  try:
   with sync_playwright() as p:
    browser=p.chromium.launch(executable_path='/opt/hermes/tools/chromium-1208/chrome-linux64/chrome',headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--disable-extensions','--no-zygote','--single-process','--js-flags=--max-old-space-size=128'])
    page=browser.new_page(viewport=dict(width=1440,height=1100))
    page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(server.origin+'/') else route.abort())
    page.route_web_socket('**/*',lambda ws:ws.close());page.on('request',lambda r:requests.append(r.url));page.on('pageerror',lambda e:errors.append(str(e)))
    page.goto(server.origin);page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
    page.evaluate("document.querySelector('.badge').textContent='SYNTHETIC · LOCALHOST · NO EXCHANGE';document.querySelector('#strategy-title').textContent='SYNTHETIC · новая стратегия'")
    page.locator('#prepare-connections').click()
    for n,leg in enumerate(config()['legs']):
     for name in ['account','api_key_index']:
      value=leg['identity'][name]
      if value is not None:page.locator(f'#leg-{n} [name={name}]').fill(str(value))
     form=page.locator(f'#setup-{n}');form.locator('[name=secret]').fill(KEYS[n]);form.locator('[name=passphrase]').fill(PASSWORD)
     with page.expect_response('**/api/live/prepare') as response:form.locator('button').click()
     assert response.value.status==200
     expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(leg['identity']['signer'])
    checks.append('accounts-first actual prepare and encrypted custody before configuration')
    page.locator('#tab-trade').click();page.locator('#new-strategy').click()
    for n in (0,1):expect(page.locator(f'#pair-select-{n} option[value=ETH]')).to_have_count(1);page.locator(f'#pair-select-{n}').select_option('ETH')
    expect(page.locator('#stepwise-enabled')).not_to_be_checked();page.locator('#stepwise-enabled').check()
    page.locator('#volume-farming summary').click();expect(page.locator('#farming-enabled')).to_be_disabled();expect(page.locator('#farming-enabled')).not_to_be_checked()
    for name,value in dict(quantity='.2',per_order_step='.1',maker_fee_bps='2',taker_fee_bps='4',reserve_bps='3',min_entry_edge_bps='5',label='synthetic-stepwise').items():page.locator(f'#config [name={name}]').fill(value)
    page.locator('#volume-farming summary').click()
    page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled()
    assert all(not v for v in page.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
    page.locator('#stepwise-enabled').scroll_into_view_if_needed();page.screenshot(path=str(OUT/'synthetic-controls-desktop.png'),full_page=True)
    page.set_viewport_size(dict(width=390,height=844));assert page.locator('#strategy-modal').evaluate('(e)=>e.scrollWidth<=e.clientWidth');page.screenshot(path=str(OUT/'synthetic-controls-mobile.png'),full_page=True);page.set_viewport_size(dict(width=1440,height=1100))
    with page.expect_response('**/api/live/configure') as response:page.locator('#save-config').click()
    assert response.value.status==200
    payload=json.loads(response.value.request.post_data)['config'];assert payload['version']==2 and payload['intent']['stepwise']['per_order_step']=='.1'
    assert not any(k in payload['intent'] for k in ['primary_price','hedge_price','primary_reference','hedge_reference'])
    assert payload['legs'][0]['asset_id']==17 and payload['legs'][1]['asset_id']==89
    checks.append('explicit v2 real form; owner cost assumptions, exact metadata; no frozen legacy price; farming unavailable; desktop/mobile')
    page.locator('#strategy-list button').click()
    for name in ['primary_passphrase','hedge_passphrase']:page.locator(f'#check [name={name}]').fill(PASSWORD)
    with page.expect_response('**/api/live/check') as response:page.locator('#check button').click()
    assert response.value.status==200 and not (root/'synthetic-sends.jsonl').exists()
    page.locator('#arming details summary').click()
    for name in ['primary_passphrase','hedge_passphrase']:page.locator(f'#start [name={name}]').fill(PASSWORD)
    page.locator('#start [name=confirmation]').fill('ARM EXACT SCOPED ORDERS')
    with page.expect_response('**/api/live/start') as response:page.locator('#start button').click()
    assert response.value.status==200
    expect(page.locator('#ledger').get_by_role('heading',name='synthetic-stepwise · Исполнено',exact=True)).to_be_visible(timeout=30000)
    deadline=time.monotonic()+5
    while server.service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
    state=server.service.status();assert not state['running'] and not state['trading_enabled']
    # Private child/order wires stay in the durable journal, never the API.
    db=sqlite3.connect((root/'worker'/'orders.sqlite3').as_uri()+'?mode=ro',uri=True)
    try:durable=json.loads(db.execute('SELECT data FROM tasks WHERE id=?',(payload['intent']['id'],)).fetchone()[0])
    finally:db.close()
    assert len(durable['children'])==2 and durable['status']=='COMPLETED_CONFIRMED' and durable['phase']=='COMPLETE'
    for index,child in enumerate(durable['children']):
     assert child['step']==index and child['status']=='COMPLETED_CONFIRMED' and child['phase']=='COMPLETE'
     assert D(child['primary_filled'])==D(child['hedge_filled'])==D('.1') and D(child['residual_base'])==0
    s=state['state'];assert 'children' not in s and 'orders' not in s and 'scope' not in s
    assert s['status']=='COMPLETED_CONFIRMED' and s['phase']=='COMPLETE'
    assert D(s['primary_filled'])==D(s['hedge_filled'])==D('.2') and D(s['residual_base'])==0
    assert s['fees_by_currency']=={'USDC':'0.04'}
    events=[row['event'] for row in s['journal']]
    assert events.count('child_priced')==2 and events.count('child_hedged_next_step')==1
    first=events.index('child_priced');second=events.index('child_priced',first+1)
    assert first<events.index('child_hedged_next_step')<second<events.index('completed_confirmed_positions_remain_open')
    for leg in ['primary','hedge']:
     fills=s['fills'][leg];assert len(fills)==2
     q=sum((D(f['quantity']) for f in fills),D(0));notional=sum((D(f['quantity'])*D(f['price']) for f in fills),D(0))
     assert D(s['analytics'][leg]['average_price'])==notional/q
     assert D(s['analytics'][leg]['quantity'])==q and s['analytics'][leg]['fees_by_currency']=={'USDC':'0.02'}
     assert s['analytics'][leg]['realized_pnl'] is None and s['analytics'][leg]['unrealized_pnl'] is None
    expect(page.locator('#stepwise-progress')).to_contain_text('общий объём .2 · объём шага .1')
    sends=[json.loads(l) for l in (root/'synthetic-sends.jsonl').read_text().splitlines()]
    assert [r['leg'] for r in sends]==['primary','hedge','primary','hedge']
    assert [r['order']['side'] for r in sends]==['buy','sell','buy','sell']
    assert all(D(r['order']['quantity'])==D('.1') for r in sends) and len({r['order']['client_id'] for r in sends})==4
    assert [r['order']['client_id'] for r in sends]==[c['orders'][leg]['client_id'] for c in durable['children'] for leg in ['primary','hedge']]
    for index,r in enumerate(sends):assert r['order']['kind']==('LIMIT' if index%2==0 else 'MARKET')
    assert all(not v for v in page.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
    page.locator('#arming details').evaluate('(e)=>e.open=false');page.locator('#monitor').scroll_into_view_if_needed();page.screenshot(path=str(OUT/'synthetic-complete-desktop.png'),full_page=True)
    page.set_viewport_size(dict(width=390,height=844));page.screenshot(path=str(OUT/'synthetic-complete-mobile.png'),full_page=True)
    checks.append('readonly check no sends; explicit start; spawned signers primary hedge primary hedge, unique IDs, quantities, fees, weighted averages and residual')
    before=(root/'synthetic-sends.jsonl').read_bytes();time.sleep(2);assert before==(root/'synthetic-sends.jsonl').read_bytes()
    page.locator('#logout').click();expect(page.locator('#workspace')).to_be_hidden();time.sleep(.3);assert before==(root/'synthetic-sends.jsonl').read_bytes()
    assert not server.service.status()['trading_enabled'];assert page.evaluate('localStorage.length+sessionStorage.length')==0
    assert all(u.startswith(server.origin+'/') for u in requests) and not errors
    checks.append('completion and revoke produce no extra sends; empty secret controls/storage; denied external HTTP and WS')
    (OUT/'state.json').write_text(json.dumps(s,indent=2));(OUT/'synthetic-orders.json').write_text(json.dumps(sends,indent=2))
    browser.close()
   result=dict(checks=checks,passed=len(checks),page_errors=errors,mode='SYNTHETIC_LOCALHOST_AUTH_KEYSTORE_SPAWNED_SIGNER_WORKER_NOT_EXCHANGE_ACCEPTANCE');(OUT/'results.json').write_text(json.dumps(result,ensure_ascii=False,indent=2));print(json.dumps(result,ensure_ascii=False))
  finally:server.shutdown();server.server_close();thread.join(3)
if __name__=='__main__':main()
