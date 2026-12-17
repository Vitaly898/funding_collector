"""Actual HTTP assets/auth/custody; synthetic localhost only, no exchange transport."""
import json
import os
from pathlib import Path
import tempfile
import threading
from playwright.sync_api import sync_playwright, expect
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner


def extended_regression(page, out, server, root):
    from tests_fc.test_extended_integration import bundle, identity
    from tests_fc.all_venues_probe import HL, EXT
    page.locator('#tab-connections').click()
    cap = '0.000500000000000001'
    for n, dep in enumerate((HL, EXT)):
        page.locator('#create-connection').click()
        page.locator(f'#connection-deployment-{n}').select_option(dep)
        page.locator(f'#leg-{n} [name=account]').fill(identity().account if n else '0x'+'11'*20)
        form = page.locator(f'#setup-{n}')
        if n:
            page.locator(f'#connection-advanced-{n} summary').click()
            page.locator(f'#leg-{n} [name=fee_rate_cap]').fill(cap)
            b = bundle()
            for name in ('api_key','stark_private_key','stark_public_key','vault'):
                form.locator(f'[name={name}]').fill(str(getattr(b,name)))
        else:
            form.locator('[name=secret]').fill('02'*32)
        form.locator('[name=passphrase]').fill('synthetic-password-long-enough')
        with page.expect_response('**/api/live/prepare') as response:
            form.locator('button').click()
        assert response.value.status == 200
        expect(page.locator('#connection-modal')).to_be_hidden()
    page.locator('#tab-trade').click()
    page.locator('#new-strategy').click()
    for n, symbol in enumerate(('XRP','XRP-USD')):
        expect(page.locator(f'#pair-select-{n} option[value="{symbol}"]')).to_be_enabled()
        page.locator(f'#pair-select-{n}').select_option(symbol)
    page.locator('#config [name=notional_usd]').fill('60')
    page.locator('#config [name=order_notional_usd]').fill('60')
    page.locator('#quote').click()
    expect(page.locator('#save-config')).to_be_enabled()
    with page.expect_response('**/api/live/configure') as response:
        page.locator('#save-config').click()
    assert response.value.status == 200, response.value.text()
    assert json.loads(response.value.request.post_data)['config']['legs'][1]['fee_rate_cap'] == cap
    assert json.loads((root/'config.json').read_text())['legs'][1]['fee_rate_cap'] == cap
    assert not (root/'worker').exists()
    page.reload()
    expect(page.locator('#workspace')).to_be_visible()
    for n, actual in enumerate(server.service.status()['connections']):
        expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(actual['signer'])
    page.locator('#new-strategy').click()
    page.locator('#strategy-advanced-1 summary').click()
    fee=page.locator('#strategy-fee-1')
    expect(fee).to_be_visible()
    expect(fee).to_be_enabled()
    expect(fee).to_have_value(cap)
    fee.fill('0.0007')
    with page.expect_response('**/api/live/status'):
        page.wait_for_timeout(2500)
    expect(fee).to_have_value('0.0007')
    expect(page.locator('#leg-1 [name=fee_rate_cap]')).to_have_value('0.0007')
    assert not any(page.locator('input[type=password]').evaluate_all('(es)=>es.map(e=>e.value)'))
    page.screenshot(path=str(out/'extended-strategy-fee.png'))
    return ['Extended actual encrypted create → close → configure; literal cap preserved; signer reload; editable strategy cap after reload']


def run(page, out, server, root):
    checks = []
    mutations = []
    page.on('request', lambda r: mutations.append(r.url.split('/')[-1]) if r.method == 'POST' and '/api/live/' in r.url else None)
    page.locator('#tab-connections').click()
    expect(page.locator('#connection-list')).to_contain_text('Подключений пока нет')
    expect(page.locator('#setup-0')).to_be_hidden()
    for cancel in ('button', 'escape'):
        page.locator('#create-connection').click()
        expect(page.locator('#connection-modal')).to_be_visible()
        page.locator('#leg-0 [name=account]').fill('discarded-draft')
        page.locator('#setup-0 [name=secret]').fill('dummy-discarded')
        if cancel == 'button':
            page.locator('#cancel-connection').click()
        else:
            page.keyboard.press('Escape')
        expect(page.locator('#connection-modal')).to_be_hidden()
        expect(page.locator('#leg-0 [name=account]')).to_have_value('')
        expect(page.locator('#setup-0 [name=secret]')).to_have_value('')
    assert mutations == [], mutations
    checks.append('empty/open/cancel/Escape: zero mutations and draft reset')
    page.locator('#create-connection').click()
    for n in (0, 1):
        page.locator('#connection-slot').select_option(str(n))
        page.locator(f'#connection-deployment-{n}').select_option('lighter-rh-mainnet' if n else 'lighter-core-mainnet')
        expect(page.locator(f'#leg-{n} [name=signer]')).to_have_attribute('type','hidden')
        expect(page.locator(f'#leg-{n} [name=account]')).to_have_accessible_name('Account Index · числовой индекс аккаунта Lighter')
        expect(page.locator(f'#leg-{n} [name=account]')).to_have_attribute('inputmode','numeric')
        technical=page.locator(f'#connection-details-{n}')
        assert not technical.evaluate('(e)=>e.open')
        technical.locator('summary').click()
        assert technical.evaluate('(e)=>e.open')
        technical.locator('summary').click()
    page.locator('#connection-slot').select_option('0')
    # All provider-specific dependencies remain wired through the original forms.
    for dep in ('lighter-core-mainnet','lighter-rh-mainnet','extended-mainnet-starknet','entropy-mainnet-io','aster-mainnet','hyperliquid-mainnet-native'):
        page.locator('#connection-deployment-0').select_option(dep)
        names = page.locator('#leg-0 input:visible').evaluate_all('(es)=>es.map(e=>e.name)')
        expected = ['account','api_key_index','secret','passphrase'] if dep.startswith('lighter') else ['account','api_key','stark_private_key','stark_public_key','vault','passphrase'] if dep.startswith('extended') else ['account','secret','passphrase']
        assert names == expected, (dep, names)
        expect(page.locator('#leg-0 [name=signer]')).to_be_hidden()
        if dep.startswith('extended'):
            advanced=page.locator('#connection-advanced-0')
            assert not advanced.evaluate('(e)=>e.open')
            advanced.locator('summary').click()
            expect(advanced.locator('[name=fee_rate_cap]')).to_be_visible()
            expect(advanced.locator('[name=fee_rate_cap]')).to_be_enabled()
            advanced.locator('summary').click()
    checks.append('deployment field dependencies')
    page.locator('#setup-0 button').click()
    assert not mutations
    expect(page.locator('#connection-modal')).to_be_visible()
    page.locator('#leg-0 [name=account]').fill('not-an-address')
    page.locator('#setup-0 [name=secret]').fill('wrong-dummy-key')
    page.locator('#setup-0 [name=passphrase]').fill('synthetic-password-long-enough')
    with page.expect_response('**/api/live/prepare') as response:
        page.locator('#setup-0 button').click()
    assert response.value.status >= 400
    expect(page.locator('#connection-message')).to_be_visible()
    expect(page.locator('#connection-message')).to_contain_text('Не удалось сохранить')
    expect(page.locator('#connection-list')).to_contain_text('Подключений пока нет')
    checks.append('blank native validation and real rejected prepare inline in dialog')
    held_errors=[]
    def hold_error(route):
        held_errors.append((route,route.fetch()))
    page.route('**/api/live/prepare',hold_error)
    for boundary in ('reopen','logout'):
        page.locator('#setup-0 [name=secret]').fill('wrong-dummy-key')
        page.locator('#setup-0 [name=passphrase]').fill('synthetic-password-long-enough')
        page.locator('#setup-0 button').click()
        for _ in range(50):
            if held_errors: break
            page.wait_for_timeout(100)
        assert held_errors
        if boundary=='reopen':
            page.locator('#cancel-connection').click()
            page.locator('#create-connection').click()
            page.locator('#leg-0 [name=account]').fill('new-draft-account')
            page.locator('#setup-0 [name=secret]').fill('new-draft-secret')
            route,response=held_errors.pop();route.fulfill(response=response)
            expect(page.locator('#connection-modal')).to_be_visible()
            expect(page.locator('#setup-0 button')).to_be_enabled()
            expect(page.locator('#connection-message')).to_have_text('')
            expect(page.locator('#setup-0 [name=secret]')).to_have_value('new-draft-secret')
        else:
            # Native modal blocks background pointer input; invoke the real logout handler
            # as an auth-boundary regression (not a bypass of setup controls).
            with page.expect_response('**/api/auth/status'):
                page.locator('#logout').evaluate('(e)=>e.click()')
            expect(page.locator('#login-panel')).to_be_visible()
            route,response=held_errors.pop();route.fulfill(response=response)
            expect(page.locator('#connection-modal')).to_be_hidden()
            expect(page.locator('#setup-0 [name=secret]')).to_have_value('')
            page.locator('#login [name=password]').fill('synthetic-owner-password')
            page.locator('#login button').click()
            expect(page.locator('#workspace')).to_be_visible()
            page.locator('#tab-connections').click()
            page.locator('#create-connection').click()
    page.unroute('**/api/live/prepare',hold_error)
    checks.append('late rejected prepare cannot alter reopened modal or survive logout; newer secrets preserved')
    page.locator('#leg-0 [name=account]').fill('0x'+'11'*20)
    page.locator('#setup-0 [name=secret]').fill('02'*32)
    page.locator('#setup-0 [name=passphrase]').fill('synthetic-password-long-enough')
    with page.expect_response('**/api/live/prepare') as response:
        page.locator('#setup-0 button').click()
    assert response.value.status == 200
    expect(page.locator('#connection-modal')).to_be_hidden()
    expect(page.locator('#connection-list .connection-card')).to_have_count(1)
    actual = server.service.status()['connections'][0]
    expect(page.locator('#leg-0 [name=signer]')).to_have_value(actual['signer'])
    assert actual['signer'] not in page.locator('#connection-list').inner_text()
    page.reload()
    expect(page.locator('#workspace')).to_be_visible()
    page.locator('#tab-connections').click()
    expect(page.locator('#connection-list .connection-card')).to_have_count(1)
    expect(page.locator('#leg-0 [name=account]')).to_have_value(actual['account'])
    checks.append('actual encrypted dummy custody save, derived identity, list persistence after reload')
    page.locator('.badge').evaluate("e=>e.textContent='SYNTHETIC LOCALHOST · NO EXCHANGE'")
    def shot(name):
        assert not any(page.locator('input[type=password]').evaluate_all('(es)=>es.map(e=>e.value)'))
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.screenshot(path=str(out/'screens'/name), full_page=not page.locator('#connection-modal').is_visible())
    page.set_viewport_size({'width':1440,'height':1000})
    shot('connections-list-desktop.png')
    page.locator('#create-connection').click()
    expect(page.locator('#connection-slot')).to_have_value('1')
    assert page.locator('#connection-slot option[value="0"]').is_disabled()
    for field in ('account','api_key_index','signer'):
        expect(page.locator(f'#leg-1 [name={field}]')).to_have_value('')
    shot('connections-create-empty-desktop.png')
    page.locator('#cancel-connection').click()
    page.set_viewport_size({'width':390,'height':844})
    shot('connections-list-mobile.png')
    checks.append('desktop/mobile no overflow, empty creation, no secrets in screenshots, occupied slot disabled')
    page.set_viewport_size({'width':1440,'height':1000})
    page.locator('#create-connection').click()
    page.locator('#connection-deployment-1').select_option('hyperliquid-mainnet-native')
    page.locator('#leg-1 [name=account]').fill('0x'+'22'*20)
    page.locator('#setup-1 [name=secret]').fill('03'*32)
    page.locator('#setup-1 [name=passphrase]').fill('synthetic-password-long-enough')
    held=[]
    def hold(route):
        response=route.fetch()
        held.append((route,response))
    page.route('**/api/live/prepare',hold)
    page.locator('#setup-1 button').click()
    for _ in range(100):
        if held: break
        page.wait_for_timeout(100)
    assert held, 'local prepare did not reach response barrier'
    page.locator('#leg-1 [name=account]').fill('0x'+'33'*20)
    page.locator('#setup-1 [name=secret]').fill('new-dummy-draft')
    route,response=held.pop()
    route.fulfill(response=response)
    expect(page.locator('#connection-list .connection-card')).to_have_count(2)
    expect(page.locator('#connection-modal')).to_be_visible()
    expect(page.locator('#leg-1 [name=account]')).to_have_value('0x'+'33'*20)
    expect(page.locator('#setup-1 [name=secret]')).to_have_value('new-dummy-draft')
    checks.append('late prepare preserves newer editor values and modal; only server identities appear in list')
    page.locator('#cancel-connection').click()
    expect(page.locator('#create-connection')).to_be_disabled()
    expect(page.locator('#connection-capacity')).to_contain_text('Заняты оба слота')
    assert len(mutations)==5, mutations
    assert not server.service.status()['trading_enabled'] and not (root/'worker').exists()
    assert page.evaluate('localStorage.length===0 && sessionStorage.length===0')
    page.locator('#logout').click()
    expect(page.locator('#login-panel')).to_be_visible()
    expect(page.locator('#connection-modal')).to_be_hidden()
    for n in (0,1):
        for field in ('account','signer','api_key_index','fee_rate_cap'):
            expect(page.locator(f'#leg-{n} [name={field}]')).to_have_value('')
    checks.append('two-slot no-overwrite capacity, no trading calls, no browser storage, logout clears all draft fields')
    return checks


def main():
    out=Path(os.environ['MARKET_BROWSER_OUT']); (out/'screens').mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir='/opt/data/cache/scratch') as temp:
        root=Path(temp)/'private'; initialize_owner(root,'synthetic-owner-password')
        server=make_server(root,port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path='/opt/hermes/tools/chromium-1208/chrome-linux64/chrome',headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=64'])
                try:
                    page=browser.new_page(viewport={'width':1440,'height':1000})
                    page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                    page.route_web_socket('**/*',lambda ws:ws.close())
                    errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                    page.goto(server.origin)
                    page.locator('#login [name=password]').fill('synthetic-owner-password');page.locator('#login button').click()
                    expect(page.locator('#workspace')).to_be_visible()
                    if os.environ.get('EXTENDED_REGRESSION'):
                        from unittest.mock import patch
                        from tests_fc.all_venues_probe import public
                        with patch('funding_collector.live_markets.public_adapter', public):
                            checks=extended_regression(page,out,server,root)
                    else:
                        checks=run(page,out,server,root)
                    assert not errors,errors
                    result={'passed':True,'checks':checks,'check_groups':len(checks),'page_errors':errors,'mode':'SYNTHETIC LOCALHOST actual HTTP auth and encrypted dummy custody; NO EXCHANGE'}
                    (out/'results.json').write_text(json.dumps(result,indent=2));print(json.dumps(result))
                finally:
                    browser.close()
        finally:
            server.shutdown();server.server_close();thread.join(3)

if __name__=='__main__':main()
