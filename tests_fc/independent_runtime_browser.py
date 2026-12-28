"""Parent-run acceptance: actual UI/HTTP/auth/Worker, synthetic transport only.

MARKET_BROWSER_OUT=/absolute/evidence python -m tests_fc.independent_runtime_browser
No browser is started by importing this module. No private exchange I/O.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch
from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import initialize_owner
from tests_fc.stepwise_sdk_probe import configuration,reader,public,HL
from tests_fc.test_stepwise_entry import Venue
from tests_fc.test_supervised import PASSWORD

OWNER='synthetic-owner-password'


class SyntheticSession(Venue):
    instances=[]
    def __init__(self,vault,spec):
        super().__init__(spec.identity,reader(spec))
        self.spec=spec;self.vault=vault;self.authority=spec.authority();self.alive=False;self.ticks=0
        self.instances.append(self)
    def unlock(self,*a,**k):self.alive=True
    unlock_readonly=unlock
    unlock_operation=unlock
    def close(self):self.alive=False;self.authority.lock()
    async def registration(self):return True
    async def leverage_state(self):return dict(current='1',maximum='5',target='1')
    async def apply_leverage(self):return await self.leverage_state()
    async def account_fees(self):raise AssertionError('fee reader forbidden')
    async def positions(self):return [dict(symbol=self.market.symbol,quantity='42'),dict(symbol='FOREIGN',quantity='5')]
    async def open_orders(self):return [dict(foreign=True)]
    async def submit(self,order):
        self.authority.check(self.identity,self.market.symbol,self.market.market_id,order)
        self.calls.append(order)
        return dict(status='UNKNOWN' if self.spec.stepwise['intent_id']=='old-unknown' else 'ACK_ONLY')
    async def order_status(self,c):
        self.ticks+=1
        return await super().order_status(c)


def main():
    from playwright.sync_api import sync_playwright,expect
    out=Path(os.environ['MARKET_BROWSER_OUT']).resolve();out.mkdir(parents=True,exist_ok=True)
    checks=[];errors=[]
    with tempfile.TemporaryDirectory(dir=out) as temp,patch('funding_collector.live_markets.public_adapter',lambda root,dep:public(root,dep)):
        root=Path(temp)/'private';initialize_owner(root,OWNER)
        raw,keys=configuration(root,HL,'lighter-core-mainnet')
        raw['intent']['id']='old-unknown'
        raw['intent']['stepwise']=dict(mode='DN_PRIVATE_INDEPENDENT_V1',total_target='.04',per_order_step='.02')
        server=make_server(root,port=0,service_factory=lambda r:LiveService(r,session_factory=SyntheticSession,public_reader=reader))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            server.service.configure(raw)
            for n,key in enumerate(keys):server.service.setup(n,key,PASSWORD)
            server.service.launch('old-unknown',True,authority_id='a'*64,epoch=server.service._epoch)
            deadline=time.monotonic()+10
            while server.service.status()['running'] and time.monotonic()<deadline:time.sleep(.02)
            assert server.service.status()['state']['status']=='UNKNOWN'
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=64'])
                try:
                    page=browser.new_page(viewport=dict(width=1440,height=1000));page.set_default_timeout(15000)
                    page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                    page.route('**/api/live/spread-history?*',lambda r:r.fulfill(status=409,json={}))
                    page.route_web_socket('**/*',lambda ws:ws.close())
                    page.on('pageerror',lambda e:errors.append(str(e)))
                    def login():
                        page.locator('#login [name=password]').fill(OWNER)
                        page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
                    def shot(name):
                        assert page.locator('input[type=password]').evaluate_all('es=>es.every(e=>!e.value)')
                        page.screenshot(path=str(out/name))
                    page.goto(server.origin);login()
                    card=page.locator('#strategy-list .strategy-card')
                    expect(card).to_contain_text('Результат неизвестен')
                    card.get_by_role('button',name='Удалить',exact=True).click()
                    with page.expect_response('**/api/live/delete-strategy') as response:page.locator('#confirm-delete').click()
                    assert response.value.status==200
                    expect(page.locator('#strategy-list .strategy-card')).to_have_count(0)
                    archived=next((root/'archives').glob('*/worker/orders.sqlite3'));oldbytes=archived.read_bytes()
                    checks.append('UNKNOWN old operation deleted through actual HTTP; immutable archive retained')
                    page.locator('#new-strategy').click()
                    for n,symbol in enumerate(('XRP','DOGE')):
                        picker=page.locator(f'#market-search-{n}')
                        picker.fill(symbol)
                        picker.press('ArrowDown')
                        picker.press('Enter')
                        expect(page.locator(f'#pair-select-{n}')).to_have_value(symbol)
                    page.locator('#config [name=notional_usd]').fill('120.44');page.locator('#config [name=order_notional_usd]').fill('60.22')
                    page.locator('.strategy-extra > summary').click()
                    page.locator('#config [name=label]').fill('new-independent')
                    page.locator('[name=history_entry_pct]').fill('-0.20')
                    page.locator('[name=history_exit_pct]').fill('0')
                    expect(page.locator('#save-config')).to_be_disabled()
                    page.locator('#create-flat-confirmed').check()
                    with page.expect_response('**/api/live/launch',timeout=60000) as launch:
                        with page.expect_response('**/api/live/configure') as response:
                            page.locator('#save-config').click()
                    assert response.value.status==200
                    assert launch.value.status==200,launch.value.json()
                    assert server.service._config.intent['stepwise']['entry_target_bps']=='-20'
                    expect(card.get_by_role('button',name='Остановить',exact=True)).to_be_visible()
                    p,h=SyntheticSession.instances[-2:];ticks=p.ticks
                    shot('independent-running.png')
                    page.locator('#logout').click();expect(page.locator('#login-panel')).to_be_visible()
                    deadline=time.monotonic()+5
                    while p.ticks<=ticks+1 and time.monotonic()<deadline:time.sleep(.02)
                    assert p.ticks>ticks+1 and p.alive and h.alive and server.service.status()['running']
                    assert len(p.calls)==1 and not h.calls
                    assert page.request.get(server.origin+'/api/live/status').status==401
                    shot('logout-worker-continues.png')
                    checks.append('actual form configure/launch permits preexisting positions/orders; logout returns401 while backend keeps ticking exactly once')
                    login();expect(card.get_by_role('button',name='Остановить',exact=True)).to_be_visible()
                    card.get_by_role('button',name='Остановить',exact=True).click()
                    expect(card).to_contain_text('Остановлена')
                    assert not p.alive and not h.alive
                    assert archived.read_bytes()==oldbytes and not errors
                    page.set_viewport_size(dict(width=390,height=844));shot('independent-stopped-mobile.png')
                    checks.append('fresh login can explicitly Stop owned resources; archive unchanged; secret fields empty; no pageerrors')
                finally:browser.close()
        finally:
            server.shutdown();server.server_close();thread.join(5)
            (out/'results.json').write_text(json.dumps(dict(checks=checks,page_errors=errors,synthetic=True),ensure_ascii=False,indent=2))
    print(json.dumps(dict(result='PASS',checks=checks),ensure_ascii=False))


if __name__=='__main__':main()
