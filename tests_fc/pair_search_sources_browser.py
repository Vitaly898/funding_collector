"""Loopback HTTP UI acceptance; synthetic public fixtures, no accounts/orders.
External Python sockets and all browser external HTTP/WS must be denied.
Run explicitly with MARKET_BROWSER_OUT and the offline-guard PYTHONPATH.
"""
import json, os, tempfile, threading, time
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright, expect
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from tests_fc.test_dynamic_native import dynamic_adapters
from tests_fc.browser_market_picker import choose_market, fill_manual_targets, market_option, read_only_catalog

SOURCE = dict(version=1, read_only=True, sources=dict(
 execution_cost=dict(state='ok', as_of='2026-12-05T00:00:00Z', markets=[dict(asset='XAU', venue='LGT', market_open=True, current_bps={'100000':0}, reference_bps={'100000':None})]),
 funding=dict(state='stale',as_of='2026-12-05T00:00:00Z',total_rows=1,rows=[dict(asset='SYNTHETIC',short_venue='Core',long_venue='RH',execution_supported=True,now_bps_hr=-0.25)])))


def main():
 out=Path(os.environ['MARKET_BROWSER_OUT']);out.mkdir(parents=True,exist_ok=True)
 checks=[];errors=[];requests=[];blocked=[];held={};hold=set();source_calls=[]
 with tempfile.TemporaryDirectory(dir=out) as temp, patch('funding_collector.live_markets.public_adapter',dynamic_adapters):
  root=Path(temp)/'private';initialize_owner(root,'synthetic-owner-password')
  server=make_server(root,port=0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  try:
   with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=96'])
    page=browser.new_page(viewport={'width':1440,'height':1000});page.set_default_timeout(7000)
    def guard(route):
     req=route.request;path=req.url.removeprefix(server.origin)
     if not req.url.startswith(server.origin+'/') or req.method!='GET' and path not in ('/api/auth/login','/api/auth/logout','/api/live/quote'):
      blocked.append(path);route.abort();return
     if path=='/api/live/entry-sources':
      source_calls.append(path)
      if 'source' in hold: held['source']=route
      elif 'error' in hold: route.fulfill(status=503,json={'error':'synthetic_unavailable'})
      else: route.fulfill(json=SOURCE)
      return
     key='quote' if path=='/api/live/quote' else 'markets' if path.startswith('/api/live/markets/') else None
     if key and key in hold:
      held[key]=(route,route.fetch());return
     route.continue_()
    page.route('**/*',guard);page.route_web_socket('**/*',lambda ws:ws.close())
    read_only_catalog(page,server.origin,['hyperliquid-mainnet-native','lighter-core-mainnet','lighter-rh-mainnet'])
    page.on('request',lambda r:requests.append({'method':r.method,'path':r.url.removeprefix(server.origin)}))
    page.on('pageerror',lambda e:errors.append(str(e)))
    def login():
     page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
    def capture(name):
     assert page.url.startswith(server.origin+'/')
     assert page.locator('input[type=password]').evaluate_all('(es)=>es.every(e=>e.value === "")')
     page.evaluate('''() => {let e=document.getElementById('qa-label');if(!e){e=document.createElement('div');e.id='qa-label';e.style='position:fixed;top:0;left:0;z-index:2147483647;background:#f4d284;color:#101010;padding:4px 8px;font:12px monospace;pointer-events:none';document.body.append(e);}e.textContent='LOCAL QA · SYNTHETIC PUBLIC DATA · NO ORDERS';}''')
     page.screenshot(path=str(out/name))
    def count(path):return sum(r['path']==path for r in requests)
    def settle():page.wait_for_timeout(100)
    def await_held(key):
     deadline=time.monotonic()+7
     while key not in held and time.monotonic()<deadline:page.wait_for_timeout(50)
     assert key in held, key
    page.goto(server.origin);login()
    page.locator('#entry-sources summary').click();settle();assert not source_calls
    checks.append('login/status/expanding sources never fetch sources automatically')
    page.locator('#new-strategy').click()
    select=page.locator('#pair-select-0');search=page.locator('#market-search-0');other=page.locator('#pair-select-1')
    choose_market(page,0,'ETH');choose_market(page,1,'DOGE')
    page.locator('.strategy-extra summary').first.click()
    page.locator('[name=notional_usd]').fill('100');page.locator('[name=order_notional_usd]').fill('20')
    fill_manual_targets(page)
    page.locator('#create-flat-confirmed').check();expect(page.locator('#save-config')).to_be_enabled()
    search.fill('xRp');page.locator('#market-search-button-0').click()
    options=page.locator('#market-list-0 [role=option]')
    state={'value':select.input_value(),'expanded':search.get_attribute('aria-expanded'),'options':options.all_text_contents()}
    (out/'search-state.json').write_text(json.dumps(state,indent=2));assert state==dict(value='',expanded='true',options=['XRP']),state
    expect(other).to_have_value('DOGE');expect(page.locator('#save-config')).to_be_disabled()
    expect(page.locator('#price-preview-0')).not_to_contain_text('ETH')
    search.press('Enter');assert count('/api/live/configure')==0
    capture('search-desktop.png');market_option(page,0,'XRP').click()
    checks.append('query clears the old selection; Enter without an active option does not choose or submit')
    search.fill('no-such-pair');expect(select).to_have_value('');expect(page.locator('#market-search-status-0')).to_contain_text('Ничего не найдено')
    expect(other).to_have_value('DOGE');search.fill('');expect(options).to_have_count(2)
    choose_market(page,0,'XRP');second=page.locator('#market-search-1');second.fill('no-match');expect(other).to_have_value('');expect(select).to_have_value('XRP')
    second.fill('dOgE');second.press('Enter');expect(other).to_have_value('');market_option(page,1,'DOGE').click()
    checks.append('both legs independent; no-match clears stale selection; clearing restores catalog without auto-selection')
    hold.add('quote');page.locator('#quote').click();page.wait_for_function("document.getElementById('quote').disabled")
    await_held('quote');search.fill('ETH');route,response=held.pop('quote');hold.remove('quote');route.fulfill(response=response)
    expect(page.locator('#quote')).to_be_enabled();expect(page.locator('#save-config')).to_be_disabled()
    checks.append('late quote cannot restore creation after pair search changed')
    hold.add('markets');page.locator('#primary-deployment').select_option('lighter-rh-mainnet');settle()
    await_held('markets')
    hold.remove('markets');page.locator('#primary-deployment').select_option('hyperliquid-mainnet-native');expect(search).to_be_enabled()
    route,response=held.pop('markets');route.fulfill(response=response);settle();search.click()
    expect(market_option(page,0,'ETH')).to_be_visible();expect(market_option(page,0,'DOGE')).to_have_count(0)
    checks.append('late deployment catalog cannot overwrite the current leg')
    search.fill('xrp');capture('search-desktop.png')
    page.set_viewport_size({'width':390,'height':844});search.scroll_into_view_if_needed();capture('search-mobile.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#close-strategy').click();page.set_viewport_size({'width':1440,'height':1000})
    button=page.locator('#refresh-entry-sources');button.click();expect(page.locator('#entry-sources-host')).to_contain_text('SYNTHETIC')
    assert len(source_calls)==1
    page.locator('#entry-sources-host input').fill('absent');expect(page.locator('#entry-sources-host')).to_contain_text('Показаны 0 из 0')
    page.locator('#entry-sources-host input').fill('');capture('sources-desktop.png')
    page.set_viewport_size({'width':390,'height':844});button.scroll_into_view_if_needed();capture('sources-mobile.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    checks.append('real explicit button loads literal bounded sources; cost filter works; desktop/mobile contain no secret inputs')
    hold.add('error');button.click();expect(page.locator('#entry-sources-status')).to_contain_text('Не удалось');hold.remove('error')
    hold.add('source');button.click();await_held('source');expect(button).to_be_disabled()
    page.locator('#logout').click();expect(page.locator('#login-panel')).to_be_visible();held.pop('source').fulfill(json=SOURCE);hold.remove('source');settle()
    expect(page.locator('#entry-sources-host')).to_be_empty();login();settle();expect(page.locator('#entry-sources-host')).to_be_empty();page.locator('#entry-sources summary').click();expect(button).to_be_enabled()
    before=len(source_calls);settle();assert len(source_calls)==before
    button.click();expect(page.locator('#entry-sources-host')).to_contain_text('SYNTHETIC')
    checks.append('source error retry; logout clears data; late response cannot repaint; relogin requires explicit refresh')
    assert not errors,errors
    assert not blocked,blocked
    assert not any(r['path'] in ['/api/live/configure','/api/live/prepare','/api/live/setup','/api/live/check','/api/live/start'] for r in requests)
    browser.close()
  finally:
   server.shutdown();server.server_close();thread.join(3)
   (out/'results.json').write_text(json.dumps(dict(checks=checks,page_errors=errors,requests=requests,blocked=blocked,source_calls=len(source_calls),mode='SYNTHETIC_LOCAL_READ_ONLY_NO_ORDERS'),ensure_ascii=False,indent=2))
 print(json.dumps({'passed':len(checks),'checks':checks},ensure_ascii=False))

if __name__=='__main__':main()
