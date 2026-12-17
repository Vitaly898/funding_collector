"""Authenticated localhost UI + synthetic public WebSocket frames; exchange I/O denied."""
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch
import time
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from playwright.sync_api import sync_playwright, expect
from tests_fc.all_venues_probe import public, HL, ENT, ASTER, EXT


def main():
    out=Path(os.environ['PRICE_BROWSER_OUT']);out.mkdir(parents=True,exist_ok=True)
    sockets=[];requests=[];errors=[]
    def route_ws(ws):
        item={'ws':ws,'url':ws.url,'closed':False,'messages':[],'nonce':100,'seq':0};sockets.append(item)
        ws.on_close(lambda *_:item.update(closed=True))
        def receive(raw):
            m=json.loads(raw);item['messages'].append(m)
            if m.get('type')=='subscribe' or m.get('method')=='subscribe':send(item,10)
        ws.on_message(receive)
        if '/orderbooks/' in ws.url or '@bookTicker' in ws.url:send(item,10)
    def send(item,mid,stale=False):
        url=item['url'];ts=int(time.time()*1000)-(60000 if stale else 0);bid=str(mid-0.0005);ask=str(mid+0.0005)
        item['seq']+=1
        if 'lighter' in url:
            channel=next(m['channel'] for m in item['messages'] if m.get('type')=='subscribe')
            msg=dict(type='subscribed/order_book',channel=channel.replace('/',':'),timestamp=ts,order_book=dict(code=0,nonce=item['nonce'],offset=item['seq'],bids=[dict(price=bid,size='1')],asks=[dict(price=ask,size='1')]))
        elif 'hyperliquid' in url:
            coin=next(m['subscription']['coin'] for m in item['messages'] if m.get('method')=='subscribe')
            msg=dict(channel='l2Book',data=dict(coin=coin,time=ts,levels=[[dict(px=bid,sz='1')],[dict(px=ask,sz='1')]]))
        elif 'asterdex' in url:msg=dict(e='bookTicker',s='DOGEUSDT',u=item['seq'],E=ts,b=bid,a=ask,B='1',A='1')
        else:msg=dict(type='SNAPSHOT',ts=ts,seq=item['seq'],data=dict(m='XRP-USD',b=[dict(p=bid,q='1')],a=[dict(p=ask,q='1')]))
        item['ws'].send(json.dumps(msg))
    with tempfile.TemporaryDirectory(dir=out) as temp,patch('funding_collector.live_markets.public_adapter',public):
        initialize_owner(temp,'synthetic-owner-password');server=make_server(temp,port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--disable-extensions','--js-flags=--max-old-space-size=128'])
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                page.route_web_socket('**/*',route_ws)
                page.on('request',lambda r:requests.append((r.method,r.url)))
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.set_default_timeout(15000);expect.set_options(timeout=15000)
                page.goto(server.origin);assert sockets==[]
                page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
                page.locator('#new-strategy').click()
                for dep,symbol in [(HL,'XRP'),(ENT,'io:OAI'),(ASTER,'DOGEUSDT'),(EXT,'XRP-USD'),('lighter-core-mainnet','DOGE'),('lighter-rh-mainnet','DOGE')]:
                    page.locator('#primary-deployment').select_option(dep)
                    expect(page.locator(f'#pair-select-0 option[value="{symbol}"]')).to_be_enabled()
                    page.locator('#pair-select-0').select_option(symbol)
                    expect(page.locator('#price-preview-0')).to_have_text('Price: 10 · Spread: 0,01%')
                    current=sockets[-1];send(current,20)
                    expect(page.locator('#price-preview-0')).to_have_text('Price: 20 · Spread: 0,005%')
                assert 'api.rh.lighter.xyz' in sockets[-1]['url']
                page.locator('#hedge-deployment').select_option(HL)
                expect(page.locator('#pair-select-1 option[value="XRP"]')).to_be_enabled();page.locator('#pair-select-1').select_option('XRP')
                expect(page.locator('#price-preview-1')).to_have_text('Price: 10 · Spread: 0,01%')
                page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled();frozen=page.locator('#quote-status').inner_text()
                send(sockets[-1],30);expect(page.locator('#price-preview-1')).to_have_text('Price: 30 · Spread: 0,003333%')
                assert page.locator('#quote-status').inner_text()==frozen
                send(sockets[-1],30,stale=True);expect(page.locator('#price-preview-1')).to_have_text('Price: — · Spread: —')
                expect(page.locator('#price-preview-1')).to_have_class('price-preview price-error')
                # Restore fresh synthetic previews for credential-empty screenshots.
                page.locator('#pair-select-1').select_option('');page.locator('#pair-select-1').select_option('XRP');expect(page.locator('#price-preview-1')).to_contain_text('Price: 10')
                for n in range(2):
                    expect(page.locator(f'#market-search-status-{n}')).to_have_text('')
                direction=page.locator('#config [name=side]').bounding_box()
                quantity=page.locator('#config [name=notional_usd]').bounding_box()
                order=page.locator('#config [name=order_notional_usd]').bounding_box()
                assert direction['y']<quantity['y'] and abs(quantity['y']-order['y'])<=1,(direction,quantity,order)
                page.locator('#strategy-title').evaluate("e=>e.textContent='Новая стратегия · синтетический WS'")
                for width,height,name in [(1440,1100,'desktop'),(390,844,'mobile')]:
                    page.set_viewport_size({'width':width,'height':height});page.locator('#strategy-modal').evaluate('e=>e.scrollTop=0')
                    assert page.locator('#strategy-modal').evaluate('e=>e.scrollWidth<=e.clientWidth')
                    assert all(not v for v in page.locator('input[type=password]').evaluate_all('es=>es.map(e=>e.value)'))
                    page.screenshot(path=str(out/f'{name}.png'))
                page.set_viewport_size({'width':1440,'height':1100});page.locator('#close-strategy').click()
                page.wait_for_timeout(200);assert all(s['closed'] for s in sockets)
                before=len(sockets);page.wait_for_timeout(1100);assert len(sockets)==before
                page.locator('#new-strategy').click();expect(page.locator('#pair-select-0')).to_be_enabled();expect(page.locator('#price-preview-0')).to_have_text('')
                page.locator('#pair-select-0').select_option('DOGE');expect(page.locator('#price-preview-0')).to_contain_text('Price: 10')
                page.locator('#close-strategy').click();page.locator('#logout').click();expect(page.locator('#workspace')).to_be_hidden()
                page.wait_for_timeout(100);assert all(s['closed'] for s in sockets)
                assert not any('/api/live/price?' in u for _,u in requests)
                assert not any('/api/live/'+x in u for _,u in requests for x in ('prepare','setup','configure','check','start','lock'))
                assert not errors,errors
                browser.close()
            (out/'results.json').write_text(json.dumps({'passed':True,'synthetic':True,'requests':requests,'sockets':[{k:v for k,v in s.items() if k!='ws'} for s in sockets],'page_errors':errors},indent=2))
            print('PASS six public WS protocols in authenticated localhost UI; message-driven updates, compact formatting, frozen quote, stale, switch/close/logout, desktop/mobile')
        finally:server.shutdown();server.server_close();thread.join(3)

if __name__=='__main__':main()
