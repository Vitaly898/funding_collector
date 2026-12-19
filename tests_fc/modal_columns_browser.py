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
from tests_fc.browser_market_picker import choose_market, read_only_catalog


def geometry(page, out):
    page.locator('#new-strategy').click()
    for n in (0, 1):
        expect(page.locator(f'#market-search-{n}')).to_be_enabled()
    # Real local search deliberately creates unequal status lengths.
    page.locator('#market-search-0').fill('no-match')
    page.locator('#market-search-1').fill('')
    records = []
    for width, height in ((1440, 1100), (1100, 700), (390, 844)):
        page.set_viewport_size({'width': width, 'height': height})
        page.locator('#configuration').evaluate('(e)=>e.scrollTop=0')
        page.screenshot(path=str(out/f'modal-{width}.png'), full_page=True)
        boxes = [[page.locator(selector).bounding_box() for selector in
                  (f'#{"primary" if n == 0 else "hedge"}-deployment',
                   f'#market-search-{n}')] for n in (0, 1)]
        assert all(b for group in boxes for b in group)
        if width > 850:
            for a, b in zip(*boxes):
                assert abs(a['y']-b['y']) <= 1, ('homologous y', width, boxes)
                assert abs(a['width']-b['width']) <= 1, ('homologous width', width, boxes)
                assert a['x']+a['width'] < b['x'], ('left/right ownership', width, boxes)
            for group in boxes:
                assert group[0]['x']+group[0]['width'] < group[1]['x'], boxes
                assert abs(group[0]['y']-group[1]['y']) <= 1, boxes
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
        choose_market(page,n,'DOGE')
    page.locator('#config [name=notional_usd]').fill('25');page.locator('#config [name=order_notional_usd]').fill('12.50')
    for width,height,name in ((1440,1100,'desktop'),(390,844,'mobile')):
        page.set_viewport_size({'width':width,'height':height})
        dialog=page.locator('#configuration')
        dialog.evaluate('(el)=>el.scrollTop=0')
        page.screenshot(path=str(out/f'strategy-{name}.png'))
        dialog.evaluate('(el)=>el.scrollTop=el.scrollHeight')
        page.screenshot(path=str(out/f'strategy-{name}-bottom.png'))


def connections(page, out, server, root):
    # Normal strategy validation must navigate into the visible creation dialog.
    page.locator('#new-strategy').click()
    page.locator('#primary-deployment').select_option('lighter-core-mainnet')
    page.locator('#hedge-deployment').select_option('lighter-rh-mainnet')
    for n in (0,1):
        expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_be_enabled()
        page.locator(f'#pair-select-{n}').select_option('DOGE')
    page.locator('#config [name=notional_usd]').fill('25')
    page.locator('#config [name=order_notional_usd]').fill('12.50')
    page.locator('#quote').click()
    expect(page.locator('#save-config')).to_be_enabled()
    page.locator('#save-config').click()
    expect(page.locator('#config-connections')).to_be_visible()
    page.locator('#config-connections').click()
    expect(page.locator('#connection-modal')).to_be_visible()
    expect(page.locator('#leg-0 [name=account]')).to_be_focused()
    page.locator('#cancel-connection').click()
    from tests_fc.connections_list_browser import run
    (out/'screens').mkdir(parents=True,exist_ok=True)
    checks=run(page,out,server,root)
    (out/'connection-checks.json').write_text(json.dumps(checks,indent=2))


def main():
    out = Path(os.environ['MARKET_BROWSER_OUT']); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp, patch('funding_collector.live_markets.public_adapter', dynamic_adapters):
        root=Path(temp)/'private'; initialize_owner(root, 'synthetic-owner-password')
        server=make_server(root,port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=128'])
                try:
                    page=browser.new_page(viewport={'width':1440,'height':1100})
                    page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                    page.route_web_socket('**/*',lambda ws:ws.close())  # HTTP routing does not guard WebSockets.
                    if sys.argv[1:2] != ['connections']:
                        read_only_catalog(page, server.origin, ['lighter-core-mainnet','lighter-rh-mainnet'])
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
                finally:
                    browser.close()
                result={'passed':True,'scenario':scenario,'page_errors':errors,
                        'mode':'REAL_LOCAL_AUTH_UI_SYNTHETIC_KEYS_AND_METADATA_NO_TRADING'}
                (out/'results.json').write_text(json.dumps(result,indent=2))
                print(json.dumps(result))
        finally:
            server.shutdown();server.server_close();thread.join(3)


if __name__ == '__main__':
    main()
