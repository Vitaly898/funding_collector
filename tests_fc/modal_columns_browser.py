"""Actual local UI geometry/onboarding; synthetic credentials, no exchange traffic."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch
from playwright.sync_api import sync_playwright, expect
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from tests_fc.test_dynamic_native import dynamic_adapters


def geometry(page, out):
    page.locator('#new-strategy').click()
    for n in (0, 1):
        expect(page.locator(f'#pair-select-{n}')).to_be_enabled()
    # Real local search deliberately creates unequal status lengths.
    page.locator('#market-search-0').fill('no-match')
    page.locator('#market-search-1').fill('')
    records = []
    for width, height in ((1440, 1100), (1100, 700), (390, 844)):
        page.set_viewport_size({'width': width, 'height': height})
        page.locator('#strategy-modal').evaluate('(e)=>e.scrollTop=0')
        page.screenshot(path=str(out/f'modal-{width}.png'), full_page=True)
        boxes = [[page.locator(selector).bounding_box() for selector in
                  (f'#{"primary" if n == 0 else "hedge"}-deployment',
                   f'#market-search-{n}', f'#pair-select-{n}')] for n in (0, 1)]
        assert all(b for group in boxes for b in group)
        if width > 760:
            for a, b in zip(*boxes):
                assert abs(a['y']-b['y']) <= 1, ('homologous y', width, boxes)
                assert abs(a['width']-b['width']) <= 1, ('homologous width', width, boxes)
                assert a['x']+a['width'] < b['x'], ('left/right ownership', width, boxes)
            for group in boxes:
                assert max(b['x'] for b in group)-min(b['x'] for b in group) <= 1, boxes
                assert group[0]['y'] < group[1]['y'] < group[2]['y'], boxes
        else:
            assert boxes[0][-1]['y']+boxes[0][-1]['height'] < boxes[1][0]['y'], boxes
        assert page.locator('#strategy-modal').evaluate('(e)=>e.scrollWidth<=e.clientWidth')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        records.append({'viewport':[width,height], 'controls':boxes})
    (out/'geometry.json').write_text(json.dumps(records, indent=2))
    # Presentation screenshots use the requested Core/RH pair, not a no-match fixture.
    page.set_viewport_size({'width':1440,'height':1100})
    page.locator('#primary-deployment').select_option('lighter-core-mainnet')
    page.locator('#hedge-deployment').select_option('lighter-rh-mainnet')
    for n in (0,1):
        expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_be_enabled()
        page.locator(f'#market-search-{n}').fill('')
        page.locator(f'#pair-select-{n}').select_option('DOGE')
    page.locator('#config [name=quantity]').fill('10');page.locator('#config [name=per_order_step]').fill('5')
    for width,height,name in ((1440,1100,'desktop'),(390,844,'mobile')):
        page.set_viewport_size({'width':width,'height':height})
        dialog=page.locator('#strategy-modal')
        dialog.evaluate('(el)=>el.scrollTop=0')
        page.screenshot(path=str(out/f'strategy-{name}.png'))
        dialog.evaluate('(el)=>el.scrollTop=el.scrollHeight')
        page.screenshot(path=str(out/f'strategy-{name}-bottom.png'))


def connections(page, out, server, root):
    page.locator('#tab-connections').click()
    for n in (0, 1):
        page.locator(f'#connection-deployment-{n}').select_option('lighter-rh-mainnet' if n else 'lighter-core-mainnet')
        signer=page.locator(f'#leg-{n} [name=signer]')
        expect(signer).to_have_attribute('type', 'hidden')
        expect(page.locator(f'#leg-{n} [name=account]')).to_have_accessible_name('Account Index · числовой индекс аккаунта Lighter')
        expect(page.locator(f'#leg-{n} [name=account]')).to_have_attribute('inputmode','numeric')
        visible=page.locator(f'#leg-{n} input:visible').evaluate_all('(els)=>els.map(e=>e.name)')
        assert visible == ['account','api_key_index','secret','passphrase'], visible
        expect(page.locator(f'#leg-{n}')).to_contain_text('зарегистрированный слот')
    # Missing derived identity must point to a visible, enabled save control.
    for n in (0,1):
        page.locator(f'#leg-{n} [name=account]').fill(str(123+n))
        page.locator(f'#leg-{n} [name=api_key_index]').fill('4')
    page.locator('#tab-trade').click();page.locator('#new-strategy').click()
    for n in (0,1):
        expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_be_enabled()
        page.locator(f'#pair-select-{n}').select_option('DOGE')
    page.locator('#config [name=quantity]').fill('10');page.locator('#config [name=per_order_step]').fill('5');page.locator('#quote').click()
    expect(page.locator('#save-config')).to_be_enabled();page.locator('#save-config').click()
    expect(page.locator('#config-message')).to_contain_text('сохраните')
    page.locator('#config-connections').click()
    button=page.locator('#setup-0 button');expect(button).to_be_visible();expect(button).to_be_enabled();expect(button).to_be_focused()
    for n in (0,1):
        form=page.locator(f'#setup-{n}')
        form.locator('[name=secret]').fill(('01' if n==0 else '02')*40)
        form.locator('[name=passphrase]').fill('synthetic-password-long-enough')
        with page.expect_response('**/api/live/prepare') as response:form.locator('button').click()
        assert response.value.status==200
        expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(server.service.status()['connections'][n]['signer'])
        assert all(not v for v in form.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
        expect(page.locator(f'#connection-info-{n}')).to_be_hidden()
        page.locator(f'#connection-details-{n} summary').click()
        expect(page.locator(f'#connection-info-{n}')).to_have_text(server.service.status()['connections'][n]['signer'])
    page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click()
    for n in (0,1):
        expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(server.service.status()['connections'][n]['signer'])
    for width,height,name in ((1440,1100,'desktop'),(390,844,'mobile')):
        page.set_viewport_size({'width':width,'height':height})
        assert not any(page.locator('input[type=password]').evaluate_all('(els)=>els.map(el=>el.value)'))
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.screenshot(path=str(out/f'connections-{name}.png'),full_page=True)
    page.set_viewport_size({'width':1440,'height':1100})
    # Every native deployment derives its signer; Extended retains its full bundle.
    for dep in ('hyperliquid-mainnet-native','entropy-mainnet-io','aster-mainnet','extended-mainnet-starknet'):
        page.locator('#connection-deployment-0').select_option(dep)
        names=page.locator('#leg-0 input:visible').evaluate_all('(els)=>els.map(e=>e.name)')
        assert names == (['account','api_key','stark_private_key','stark_public_key','vault','passphrase'] if dep.startswith('extended') else ['account','secret','passphrase']), names
        expect(page.locator('#leg-0 [name=signer]')).to_be_hidden()
        if dep.startswith('extended'):
            advanced=page.locator('#connection-advanced-0')
            assert not advanced.evaluate('(e)=>e.open')
            advanced.locator('summary').click()
            expect(advanced.locator('[name=fee_rate_cap]')).to_be_visible()
            expect(advanced.locator('[name=fee_rate_cap]')).to_be_enabled()
    page.set_viewport_size({'width':390,'height':844})
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert not (root/'worker').exists()


def main():
    out = Path(os.environ['MARKET_BROWSER_OUT']); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp, patch('funding_collector.live_markets.public_adapter', dynamic_adapters):
        root=Path(temp)/'private'; initialize_owner(root, 'synthetic-owner-password')
        server=make_server(root,port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=128'])
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                page.route_web_socket('**/*',lambda ws:ws.close())  # HTTP routing does not guard WebSockets.
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(server.origin)
                page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click()
                expect(page.locator('#workspace')).to_be_visible()
                page.evaluate("document.querySelector('.badge').textContent='SYNTHETIC · LOCALHOST · NO EXCHANGE';document.querySelector('#strategy-title').textContent='SYNTHETIC · новая стратегия'")
                assert not any(page.locator('input[type=password]').evaluate_all('(els)=>els.map(e=>e.value)'))
                scenario=sys.argv[1] if len(sys.argv)>1 else 'geometry'
                if scenario=='connections':connections(page,out,server,root)
                else:geometry(page,out)
                assert not errors, errors
                assert not server.service.status()['trading_enabled'] and not (root/'worker').exists()
                browser.close()
                result={'passed':True,'scenario':scenario,'page_errors':errors,
                        'mode':'REAL_LOCAL_AUTH_UI_SYNTHETIC_KEYS_AND_METADATA_NO_TRADING'}
                (out/'results.json').write_text(json.dumps(result,indent=2))
                print(json.dumps(result))
        finally:
            server.shutdown();server.server_close();thread.join(3)


if __name__ == '__main__':
    main()
