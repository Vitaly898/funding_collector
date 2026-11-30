"""New UI farming refusal, then explicit persisted-legacy FarmingWorker replay.
Real localhost browser -> Auth/KeyStore/spawned signers, not a NEW UI feature.
Synthetic venue acceptance only. All non-loopback transport denied.
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.signer_session import SignerSession
from funding_collector.web_auth import initialize_owner
from funding_collector.farming import FarmingWorker
from tests_fc.farming_probe import offline_factory
from tests_fc.supervised_probe import public_reader
from tests_fc.test_supervised import config,KEYS,PASSWORD
from tests_fc.test_live_markets import adapters
from playwright.sync_api import sync_playwright,expect

OUT=Path(os.environ['MARKET_BROWSER_OUT'])

def main():
    OUT.mkdir(parents=True,exist_ok=True)
    started=time.monotonic();offset=[0];checks=[];errors=[];requests=[]
    def factory(v,s):return SignerSession(v,s,factory=offline_factory)
    def service(root):return LiveService(root,session_factory=factory,public_reader=public_reader)
    def worker(*a,**kw):return FarmingWorker(*a,clock=lambda:time.time()+offset[0],choose_delay=lambda lo,hi:lo,**kw)
    with tempfile.TemporaryDirectory(prefix='acceptance-',dir=OUT) as temp,patch('funding_collector.live_markets.public_adapter',adapters),patch('funding_collector.farming.FarmingWorker',worker):
        root=Path(temp)/'private';initialize_owner(root,'synthetic-owner-password')
        server=make_server(root,port=0,service_factory=service)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--disable-extensions','--no-zygote','--single-process'],timeout=30000)
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(server.origin+'/') else route.abort())
                page.route_web_socket('**/*',lambda ws:ws.close())  # HTTP routing does not guard WebSockets.
                page.on('request',lambda r:requests.append(r.url.split('?')[0]))
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(server.origin);expect(page.locator('#login-panel')).to_be_visible()
                assert not any('/api/live/' in u for u in requests);checks.append('anonymous API boundary')
                page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click()
                expect(page.locator('#workspace')).to_be_visible()
                page.locator('#new-strategy').click();page.locator('#volume-farming summary').click()
                expect(page.locator('#farming-enabled')).not_to_be_checked()
                expect(page.locator('[name=hold_seconds]')).to_be_disabled()
                for select in ('#primary-deployment','#hedge-deployment'):
                    deployments=page.locator(select+' option').evaluate_all('(els)=>els.map(e=>e.value)')
                    for dep in deployments:
                        page.locator(select).select_option(dep)
                        expect(page.locator('#farming-enabled')).to_be_disabled()
                        expect(page.locator('#farming-enabled')).not_to_be_checked()
                        for name in ('hold_seconds','min_delay_seconds','max_delay_seconds','max_cycles','max_turnover','max_fees'):
                            expect(page.locator('[name='+name+']')).to_be_disabled()
                page.locator('#primary-deployment').select_option('hyperliquid-mainnet-native')
                page.locator('#hedge-deployment').select_option('lighter-core-mainnet')
                checks.append('NEW UI: farming unavailable for every venue on either leg, including native/Core/RH; no enabled policy controls')
                page.locator('#farming-enabled').scroll_into_view_if_needed()
                page.screenshot(path=str(OUT/'farming-controls-desktop.png'),full_page=True)
                page.set_viewport_size({'width':390,'height':844})
                assert page.locator('#strategy-modal').evaluate('(el)=>el.scrollWidth<=el.clientWidth')
                page.screenshot(path=str(OUT/'farming-controls-mobile.png'),full_page=True)
                checks.append('desktop/mobile farming controls no horizontal overflow')
                page.set_viewport_size({'width':1440,'height':1100})
                page.locator('#close-strategy').click();page.locator('#tab-connections').click()
                for n,leg in enumerate(config()['legs']):
                    for name in ['account','api_key_index']:
                        v=leg['identity'][name]
                        if v is not None:page.locator('#leg-'+str(n)+' [name='+name+']').fill(str(v))
                    form=page.locator('#setup-'+str(n));form.locator('[name=secret]').fill(KEYS[n]);form.locator('[name=passphrase]').fill(PASSWORD)
                    with page.expect_response('**/api/live/prepare') as response:form.locator('button').click()
                    assert response.value.status==200
                    expect(page.locator('#leg-'+str(n)+' [name=signer]')).to_have_value(leg['identity']['signer'])
                page.locator('#tab-trade').click();page.locator('#new-strategy').click()
                expect(page.locator('#pair-select-0 option[value=ETH]')).to_have_count(1);expect(page.locator('#pair-select-1 option[value=ETH]')).to_have_count(1)
                for n in range(2):page.locator('#pair-select-'+str(n)).select_option('ETH')
                page.locator('#config [name=quantity]').fill('0.02');page.locator('#config [name=per_order_step]').fill('0.02');page.locator('#config [name=label]').fill('farming-browser')
                with page.expect_response('**/api/live/quote') as quote_response:page.locator('#quote').click()
                assert quote_response.value.status==200
                quote=quote_response.value.json()
                expect(page.locator('#save-config')).to_be_enabled()
                with page.expect_response('**/api/live/configure') as response:page.locator('#save-config').click()
                assert response.value.status==200
                payload=json.loads(response.value.request.post_data)['config']
                assert payload['version']==2 and 'farming' not in payload
                assert payload['legs'][0]['asset_id']==17 and payload['legs'][1]['asset_id']==89
                checks.append('NEW UI: real configure HTTP emits auto-cost v2 without farming and with exact metadata IDs')
                # Exercise the real exported serializer without changing disabled
                # DOM controls: even a forged opt-in cannot produce a policy.
                import subprocess
                builder=subprocess.run(['node','-e',"const a=require('./funding_collector/live_ui/app.js'); for(const mode of [undefined,'legacy','DN_PRIVATE_STEPWISE_PAIR_COST_V2']) { let refused=false; try {a.buildFarmingPolicy({farming_enabled:'on',mode});} catch(e) {refused=e.message==='UNSUPPORTED_FARMING';} if(!refused)process.exit(1); }"],capture_output=True,text=True,check=True,timeout=10)
                checks.append('NEW serializer: forged farming opt-in/mode flags rejected, not a hidden legacy UI mode')

                # INTERNAL PERSISTED-LEGACY FIXTURE ONLY, not a NEW UI feature.
                legacy=json.loads(json.dumps(payload));legacy['version']=1
                legacy['intent']={k:payload['intent'][k] for k in ('id','quantity','side')}
                for n,name in enumerate(('primary','hedge')):
                    legacy['intent'][name+'_price']=quote['legs'][n]['price']
                    legacy['intent'][name+'_reference']=quote['legs'][n]['reference']
                legacy['farming']=dict(hold_seconds=60,min_delay_seconds=5,max_delay_seconds=5,max_cycles=2,max_turnover='25000',max_fees='1')
                server.service.configure(legacy)
                assert json.loads((root/'config.json').read_text())==legacy
                page.reload();expect(page.locator('#workspace')).to_be_visible()
                assert not server.service.status()['running'] and not server.service.status()['trading_enabled']
                assert not (root/'worker').exists()
                checks.append('LEGACY persisted fixture: exact bounded farming policy and quoted metadata; reload never auto-arms')
                assert all((root/f'vault-{n}'/'key.json').exists() for n in range(2))
                checks.append('actual encrypted KeyStore with synthetic keys')
                page.locator('#tab-trade').click();page.locator('#strategy-list button').click()
                for name in ['primary_passphrase','hedge_passphrase']:page.locator('#check [name='+name+']').fill(PASSWORD)
                with page.expect_response('**/api/live/check') as response:page.locator('#check button').click()
                assert response.value.status==200 and not (root/'worker').exists()
                checks.append('real spawned readonly signer check has no Worker/orders')
                page.locator('#arming details summary').click()
                for name in ['primary_passphrase','hedge_passphrase']:page.locator('#start [name='+name+']').fill(PASSWORD)
                page.locator('#start [name=confirmation]').fill('ARM EXACT SCOPED ORDERS')
                with page.expect_response('**/api/live/start') as response:page.locator('#start button').click()
                assert response.value.status==200
                expect(page.locator('#farming-progress')).to_contain_text('Удержание',timeout=15000)
                assert server.service.status()['state']['phase']=='HOLDING'
                for n in range(2):assert len(json.loads((root/f'signer-{n}'/'fake-exchange.json').read_text()))==1
                page.locator('#arming details').evaluate('(el)=>el.open=false')
                page.screenshot(path=str(OUT/'holding.png'),full_page=True)
                checks.append('actual spawned signer/Worker primary then hedge; holding starts only after fills')
                offset[0]=61
                expect(page.locator('#farming-progress')).to_contain_text('Пауза между циклами',timeout=15000)
                state=server.service.status()['state'];assert state['residual_base']=='0.00';assert state['farming']['chosen_delay']==5
                page.screenshot(path=str(OUT/'flat-delay.png'),full_page=True)
                checks.append('both reduce-only closes confirmed flat before persisted delay')
                offset[0]=67
                expect(page.locator('#farming-progress')).to_contain_text('Цикл 2 / 2',timeout=15000)
                expect(page.locator('#farming-progress')).to_contain_text('Удержание',timeout=15000)
                offset[0]=128
                expect(page.locator('#ledger').get_by_role('heading',name='farming-browser · Циклы завершены · обе ноги закрыты',exact=True)).to_be_visible(timeout=15000)
                deadline=time.monotonic()+5
                while server.service.status()['running'] and time.monotonic()<deadline:time.sleep(.05)
                state=server.service.status();assert not state['running'] and not state['trading_enabled']
                assert state['state']['residual_base']=='0.00'
                from decimal import Decimal
                assert state['state']['fees_by_currency']=={'USDC':'0.08'}
                assert state['state']['farming']['cycle']==2
                assert Decimal(state['state']['farming']['turnover_reserved'])<=Decimal(legacy['farming']['max_turnover'])
                assert all(Decimal(state['state']['analytics'][leg]['signed_base'])==0 for leg in ('primary','hedge'))
                for n in range(2):
                    orders=json.loads((root/f'signer-{n}'/'fake-exchange.json').read_text())
                    assert len(orders)==4 and len({o['client_id'] for o in orders})==4
                    assert [o['reduce_only'] for o in orders]==[False,True,False,True]
                expect(page.locator('#ledger')).to_contain_text('Подтверждённые сделки закрытия')
                page.screenshot(path=str(OUT/'done.png'),full_page=True)
                checks.append('two bounded cycles done; exactly four distinct orders/venue, owned reduce-only closes and zero exposure')
                assert page.evaluate('localStorage.length+sessionStorage.length')==0
                assert all(not v for v in page.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
                page.locator('#logout').click();expect(page.locator('#workspace')).to_be_hidden()
                assert not server.service.status()['trading_enabled'];checks.append('logout locks authority and clears secrets; no browser storage')
                assert not errors,errors;assert all(u.startswith(server.origin+'/') for u in requests)
                browser.close()
            result=dict(checks=checks,passed=len(checks),elapsed_seconds=round(time.monotonic()-started,3),page_errors=errors,mode='LEGACY_PERSISTED_FARMING_COMPAT_NOT_NEW_UI_FEATURE',legacy_fixture=True,new_ui_farming='unavailable_all_venues',clock='test-only offset; real monotonic authority expiry unchanged')
            (OUT/'results.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');print(json.dumps(result,ensure_ascii=False))
        finally:server.shutdown();server.server_close();thread.join(3)

if __name__=='__main__':main()
