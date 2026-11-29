"""Real localhost HTTP + synthetic books. No custody, orders, or exchange I/O."""
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch
from types import SimpleNamespace
import time
from funding_collector.domain import Market, Book
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from playwright.sync_api import sync_playwright, expect


def main():
    out=Path(os.environ['PRICE_BROWSER_OUT']);out.mkdir(parents=True,exist_ok=True)
    reads=[];requests=[];errors=[];clock={'price':12,'down':False,'stale':False}
    def factory(root,dep):
        reads.append(dep)
        row=dict(symbol='ODD_SYNTH',market_id=73 if dep=='lighter-core-mainnet' else 91,market_type='perp',status='active',supported_size_decimals=3,supported_price_decimals=2,min_base_amount='0.001',min_quote_amount='1')
        def snapshot(symbol):
            if clock['down'] and dep=='lighter-core-mainnet':raise OSError('synthetic outage')
            p=clock['price']+(0 if dep=='lighter-core-mainnet' else 20)
            return Market(row),Book(dict(bids=[dict(price=str(p),remaining_base_amount='5')],asks=[dict(price=str(p+1),remaining_base_amount='5')]),time.time()-(61 if clock['stale'] else 0)),{}
        return SimpleNamespace(client=SimpleNamespace(get=lambda route:(dict(code=200,order_book_details=[row]),time.time())),snapshot=snapshot)
    with tempfile.TemporaryDirectory(dir=out) as temp,patch('funding_collector.live_markets.public_adapter',factory):
        print('fixture: initializing synthetic owner',flush=True)
        initialize_owner(temp,'synthetic-owner-password');server=make_server(temp,port=0)
        print('fixture: localhost ready',flush=True)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process'])
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                page.on('request',lambda r:requests.append((r.method,r.url)))
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.on('response',lambda r:print('HTTP',r.status,r.url,flush=True))
                page.set_default_timeout(15000)
                expect.set_options(timeout=15000)
                page.goto(server.origin);page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click();expect(page.locator('#workspace')).to_be_visible()
                page.locator('#new-strategy').click()
                page.locator('#primary-deployment').select_option('lighter-core-mainnet');page.locator('#hedge-deployment').select_option('lighter-rh-mainnet')
                for n in range(2):
                    expect(page.locator(f'#pair-select-{n} option[value=ODD_SYNTH]')).to_have_count(1)
                    page.locator(f'#pair-select-{n}').select_option('ODD_SYNTH')
                expect(page.locator('#price-preview-0')).to_contain_text('Бид (покупатели) 12')
                expect(page.locator('#price-preview-1')).to_contain_text('Бид (покупатели) 32')
                assert 'Список биржи загружен' not in page.locator('#strategy-modal').inner_text()
                assert page.locator('[id^=instrument-]').count()==0
                assert page.locator('#primary-deployment').evaluate("e=>getComputedStyle(e).appearance")=='none'
                position=page.locator('#primary-deployment').evaluate("e=>getComputedStyle(e).backgroundPosition")
                assert position in ('right 14px center','calc(100% - 14px) 50%'),position
                assert '/caret.svg' in page.locator('#primary-deployment').evaluate("e=>getComputedStyle(e).backgroundImage")
                page.locator('#quote').click();expect(page.locator('#save-config')).to_be_enabled();frozen=page.locator('#quote-status').inner_text()
                clock['price']=14
                expect(page.locator('#price-preview-0')).to_contain_text('Бид (покупатели) 14',timeout=12000)
                assert page.locator('#quote-status').inner_text()==frozen
                page.locator('#market-search-0').fill('no match');expect(page.locator('#pair-select-0')).to_have_value('ODD_SYNTH');expect(page.locator('#price-preview-0')).to_contain_text('14')
                page.locator('#market-search-0').fill('')
                clock['down']=True;clock['price']=16
                expect(page.locator('#price-preview-0')).to_contain_text('Устарело/нет свежей цены',timeout=12000)
                expect(page.locator('#price-preview-1')).to_contain_text('Бид (покупатели) 36',timeout=12000)
                clock['down']=False
                expect(page.locator('#price-preview-0')).to_contain_text('Бид (покупатели) 16',timeout=12000)
                # Layout and captures are explicitly synthetic public previews.
                page.locator('#strategy-title').evaluate("e=>e.textContent='Новая стратегия · синтетическое превью'")
                for width,height,name in [(1440,1100,'desktop'),(1100,700,'short'),(390,844,'mobile')]:
                    page.set_viewport_size({'width':width,'height':height});page.locator('#strategy-modal').evaluate('e=>e.scrollTop=0')
                    assert page.locator('#strategy-modal').evaluate('e=>e.scrollWidth<=e.clientWidth')
                    for a,b in [('#primary-deployment','#hedge-deployment'),('#market-search-0','#market-search-1'),('#pair-select-0','#pair-select-1')]:
                        l=page.locator(a).bounding_box();r=page.locator(b).bounding_box()
                        if width>760:assert abs(l['y']-r['y'])<=1 and abs(l['width']-r['width'])<=1 and l['x']<r['x']
                        else:assert l['y']<r['y']
                    assert all(not value for value in page.locator('input[type=password]').evaluate_all('es=>es.map(e=>e.value)'))
                    page.screenshot(path=str(out/f'{name}.png'))
                page.set_viewport_size({'width':1440,'height':1100})
                page.locator('#close-strategy').click();before=len([u for _,u in requests if '/price?' in u]);page.wait_for_timeout(5500);assert len([u for _,u in requests if '/price?' in u])==before
                page.locator('#new-strategy').click();expect(page.locator('#pair-select-0')).to_be_enabled()
                expect(page.locator('#price-preview-0')).to_have_text('')
                page.locator('#pair-select-0').select_option('ODD_SYNTH');expect(page.locator('#price-preview-0')).to_contain_text('Бид')
                clock['stale']=True;expect(page.locator('#price-preview-0')).to_contain_text('Устарело/нет свежей цены',timeout=12000)
                page.locator('#close-strategy').click();page.locator('#logout').click();expect(page.locator('#workspace')).to_be_hidden()
                assert not any('/api/live/'+x in u for _,u in requests for x in ('prepare','setup','configure','check','start','lock'))
                assert all(m=='GET' for m,u in requests if '/price?' in u)
                assert not errors,errors
                browser.close()
            (out/'results.json').write_text(json.dumps({'passed':True,'synthetic':True,'requests':requests,'adapter_reads':reads,'page_errors':errors},indent=2))
            print('PASS synthetic previews; changing prices, frozen quote, independent errors, close/reopen/logout, responsive geometry')
        finally:server.shutdown();server.server_close();thread.join(3)

if __name__=='__main__':main()
