"""Actual localhost Auth/UI/backend browser regressions, no exchange transport.

Dummy execution keys only. Never selects a signer factory or sends orders.
Run explicitly: MARKET_BROWSER_OUT=... python -m tests_fc.strategy_setup_browser
"""
import json,os,tempfile,threading,time
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright,expect
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from funding_collector.keystore import _binding
from tests_fc.test_dynamic_native import dynamic_adapters

CORE='lighter-core-mainnet';RH='lighter-rh-mainnet'

def main():
 out=Path(os.environ['MARKET_BROWSER_OUT']);out.mkdir(parents=True,exist_ok=True)
 started=time.monotonic();checks=[];errors=[];requests=[]
 with tempfile.TemporaryDirectory(dir=out) as temp,patch('funding_collector.live_markets.public_adapter',dynamic_adapters):
  root=Path(temp)/'private';initialize_owner(root,'synthetic-owner-password')
  server=make_server(root,port=0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  try:
   with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=128'])
    try:
     page=browser.new_page(viewport={'width':1440,'height':1100})
     page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
     page.route_web_socket('**/*',lambda ws:ws.close())  # HTTP routing does not guard WebSockets.
     page.on('request',lambda r:requests.append(r.url.removeprefix(server.origin)))
     page.on('pageerror',lambda e:errors.append(str(e)))
     page.goto(server.origin);page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
     page.locator('#new-strategy').click();page.locator('#primary-deployment').select_option(CORE);page.locator('#hedge-deployment').select_option(RH)
     for n in (0,1):
      expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_be_enabled();page.locator(f'#pair-select-{n}').select_option('DOGE')
      page.locator('#config [name=notional_usd]').fill('25');page.locator('#config [name=order_notional_usd]').fill('12.50');page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled()
     before=len(requests);page.locator('#save-config').click();expect(page.locator('#config-message')).to_contain_text('Первая биржа')
     assert '/api/live/configure' not in requests[before:]
     assert page.locator('#config-message').evaluate('(e)=>e.closest("dialog").open')
     page.screenshot(path=str(out/'missing-account.png'),full_page=True)
     page.locator('#config-connections').click();expect(page.locator('#connections')).to_be_visible()
     assert page.locator('#leg-0 [name=account]').evaluate('(e)=>e===document.activeElement')
     checks.append('missing connection: actionable modal error, zero configure requests, focus link')
     # In the new flow an incomplete identity cannot reach configuration:
     # native creation validation points at the missing API index before prepare.
     page.locator('#leg-0 [name=account]').fill('123')
     page.locator('#setup-0 [name=secret]').fill('01'*40)
     page.locator('#setup-0 [name=passphrase]').fill('synthetic-password-long-enough')
     before=len(requests);page.locator('#setup-0 button').click()
     assert page.locator('#leg-0 [name=api_key_index]').evaluate('(e)=>e.validity.valueMissing && e===document.activeElement')
     assert not any(r in ('/api/live/prepare','/api/live/configure') for r in requests[before:])
     checks.append('empty API index: exact native field error before prepare/configure')
     for n,dep in enumerate((CORE,RH)):
      if n:page.locator('#create-connection').click()
      page.locator('#connection-slot').select_option(str(n))
      page.locator(f'#connection-deployment-{n}').select_option(dep)
      page.locator(f'#leg-{n} [name=account]').fill(str(123+n))
      page.locator(f'#leg-{n} [name=api_key_index]').fill('4')
      form=page.locator(f'#setup-{n}');key=('01' if n==0 else '02')*40
      form.locator('[name=secret]').fill(key);form.locator('[name=passphrase]').fill('synthetic-password-long-enough')
      with page.expect_response('**/api/live/prepare') as response:form.locator('button').click()
      assert response.value.status==200,response.value.json()
      expect(form.locator('[name=secret]')).to_have_value('');expect(form.locator('[name=passphrase]')).to_have_value('')
      expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(_binding(dep,str(123+n),4,key).signer)
     assert not server.service.status()['configured'] and not (root/'worker').exists()
     checks.append('both accounts encrypted before any strategy, automatic fingerprint, secrets cleared')
     page.locator('#tab-trade').click();page.locator('#new-strategy').click()
     for n in (0,1):
      expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_be_enabled();page.locator(f'#pair-select-{n}').select_option('DOGE')
      page.locator('#config [name=notional_usd]').fill('25');page.locator('#config [name=order_notional_usd]').fill('12.50')
      page.locator('#config [name=label]').fill('core-rh-regression');page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled()
      for name,value,message in [('notional_usd','0','Укажи общий объём'),('order_notional_usd','','Укажи размер заявки'),('order_notional_usd','30','Размер заявки больше общего объёма')]:
       page.locator(f'#config [name={name}]').fill(value);before=len(requests)
       expect(page.locator('#save-config')).to_be_disabled()
       page.locator('#quote').click();expect(page.locator('#entry-sizing-status')).to_contain_text(message)
       expect(page.locator('#save-config')).to_be_disabled()
       assert '/api/live/configure' not in requests[before:]
       page.locator('#config [name=notional_usd]').fill('25');page.locator('#config [name=order_notional_usd]').fill('12.50')
     checks.append('invalid total/empty or oversized step: actionable error before fetch')
     before=len(requests);page.locator('#market-search-0').fill('no-match');page.locator('#market-search-button-0').click()
     expect(page.locator('#market-search-status-0')).to_contain_text('Ничего не найдено');expect(page.locator('#pair-select-0')).to_have_value('')
     expect(page.locator('#save-config')).to_be_disabled();assert not any('/markets/' in r or r=='/api/live/configure' for r in requests[before:])
     assert page.locator('#pair-select-1').input_value()=='DOGE'
     page.locator('#market-search-0').fill('doge');page.locator('#market-search-0').press('Enter')
     expect(page.locator('#pair-select-0 option[value=DOGE]')).to_be_enabled();expect(page.locator('#pair-select-0')).to_have_value('')
     checks.append('per-venue search/Enter clears nonmatching selection and quote; zero catalog/configure fetch')
     page.locator('#pair-select-0').select_option('DOGE');page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled()
     page.set_viewport_size({'width':390,'height':844});assert page.locator('#strategy-modal').evaluate('(e)=>e.scrollWidth<=e.clientWidth')
     page.screenshot(path=str(out/'modal-mobile.png'),full_page=True);page.set_viewport_size({'width':1440,'height':1100})
     with page.expect_response('**/api/live/configure') as response:page.locator('#save-config').click()
     assert response.value.status==200,response.value.json();expect(page.locator('#strategy-list')).to_contain_text('DOGE')
     checks.append('real configure HTTP 200 and strategy visible, mobile no modal overflow')
     page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click()
     expect(page.locator('#leg-0 [name=account]')).to_have_value('123');expect(page.locator('#leg-1 [name=account]')).to_have_value('124')
     checks.append('saved connections restored after reload')
     # Saved slots are intentionally immutable in this UI. Unknown status must
     # not allow creation; late draft hydration is covered by connection_drafts_browser.
     held=[];page.route('**/api/live/status',lambda route:held.append(route))
     page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click()
     expect(page.locator('#create-connection')).to_be_disabled()
     page.wait_for_function('document.querySelector("#workspace").hidden===false')
     assert len(held)==1
     with page.expect_response('**/api/live/status'):held.pop().continue_()
     expect(page.locator('#connection-list .connection-card')).to_have_count(2)
     expect(page.locator('#create-connection')).to_be_disabled()
     expect(page.locator('#leg-0 [name=account]')).to_have_value('123')
     expect(page.locator('#leg-1 [name=account]')).to_have_value('124')
     checks.append('delayed initial status gates creation and preserves occupied slots')
     page.screenshot(path=str(out/'connections-desktop.png'),full_page=True)
     assert not server.service.status()['trading_enabled'];assert not any(r in ('/api/live/check','/api/live/start') for r in requests)
     page.locator('#logout').click();expect(page.locator('#login-panel')).to_be_visible()
     assert all(page.locator(f'#leg-{n} [name=account]').input_value()=='' for n in (0,1))
     assert not errors,errors
     checks.append('logout clears connection fields, no orders/account check, no page errors')
    finally:
     browser.close()
  finally:
   server.shutdown();server.server_close();thread.join(3)
   (out/'results.json').write_text(json.dumps(dict(mode='REAL_LOCAL_AUTH_BACKEND_DUMMY_KEYS_SYNTHETIC_METADATA_NO_TRADING',checks=checks,page_errors=errors,elapsed_seconds=round(time.monotonic()-started,3)),ensure_ascii=False,indent=2))
 print(json.dumps(dict(passed=len(checks),checks=checks,page_errors=errors),ensure_ascii=False))

if __name__=='__main__':main()
