"""Local browser regressions for delayed hydration/prepare; dummy custody only.
Run: MARKET_BROWSER_OUT=... python -m tests_fc.connection_drafts_browser hydration|pending
"""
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
from tests_fc.test_supervised import PASSWORD


def main():
    scenario = sys.argv[1]
    out = Path(os.environ['MARKET_BROWSER_OUT'])
    out.mkdir(parents=True, exist_ok=True)
    entered = threading.Event()
    resume = threading.Event()
    from funding_collector import keystore
    real_derive = keystore._derive

    def delayed_derive(*args):
        entered.set()
        assert resume.wait(10), 'KDF barrier timeout'
        return real_derive(*args)

    with tempfile.TemporaryDirectory(dir=out) as temp:
        root = Path(temp)/'private'
        initialize_owner(root, 'synthetic-owner-password')
        server = make_server(root, port=0)
        if scenario == 'hydration':
            server.service.prepare(0, 'hyperliquid-mainnet-native', '0x'+'11'*20, None, '02'*32, PASSWORD)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH', '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'), headless=True, args=['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--no-zygote','--single-process','--js-flags=--max-old-space-size=128'])
                try:
                    page = browser.new_page()
                    page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                    page.route_web_socket('**/*',lambda ws:ws.close())  # HTTP routing does not guard WebSockets.
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    held = []
                    if scenario == 'hydration':
                        page.route('**/api/live/status', lambda r: held.append(r))
                    page.goto(server.origin)
                    page.locator('#login [name=password]').fill('synthetic-owner-password')
                    page.locator('#login button').click()
                    expect(page.locator('#workspace')).to_be_visible()
                    page.locator('#tab-connections').click()
                    if scenario == 'hydration':
                        # Until authoritative status arrives, no free-slot assumption is safe.
                        expect(page.locator('#create-connection')).to_be_disabled()
                        assert len(held) == 1
                        with page.expect_response('**/api/live/status'):
                            held.pop().continue_()
                        expect(page.locator('#vault-state')).to_contain_text('ключ зашифрован')
                        page.unroute('**/api/live/status')
                        page.locator('#create-connection').click()
                        expect(page.locator('#connection-slot')).to_have_value('1')
                        page.locator('#setup-1 [name=secret]').fill('03'*32)
                        page.locator('#setup-1 [name=passphrase]').fill(PASSWORD)
                        with page.expect_response('**/api/live/status'):
                            page.wait_for_timeout(2200)
                        expect(page.locator('#setup-1 [name=secret]')).to_have_value('03'*32)
                        expect(page.locator('#setup-1 [name=passphrase]')).to_have_value(PASSWORD)
                    else:
                        expect(page.locator('#vault-state')).to_contain_text('ключ не настроен')
                        page.locator('#create-connection').click()
                        page.locator('#connection-slot').select_option('1')
                        page.locator('#leg-1 [name=account]').fill('123')
                        page.locator('#leg-1 [name=api_key_index]').fill('4')
                        page.locator('#setup-1 [name=secret]').fill('01'*40)
                        page.locator('#setup-1 [name=passphrase]').fill(PASSWORD)
                        with patch('funding_collector.keystore._derive', side_effect=delayed_derive):
                            page.locator('#setup-1 button').click()
                            assert entered.wait(5), 'prepare never entered KDF'
                            page.locator('#leg-1 [name=account]').fill('999')
                            page.locator('#leg-1 [name=api_key_index]').fill('7')
                            page.locator('#connection-deployment-1').select_option('lighter-rh-mainnet')
                            # A normal poll must not erase edits while save is pending.
                            with page.expect_response('**/api/live/status'):
                                page.wait_for_timeout(2200)
                            expect(page.locator('#leg-1 [name=account]')).to_have_value('999')
                            with page.expect_response('**/api/live/prepare') as response:
                                resume.set()
                            assert response.value.status == 200
                            expect(page.locator('#connection-message')).to_contain_text('Новый черновик не сохранён')
                        expect(page.locator('#leg-1 [name=account]')).to_have_value('999')
                        expect(page.locator('#leg-1 [name=api_key_index]')).to_have_value('7')
                        expect(page.locator('#connection-deployment-1')).to_have_value('lighter-rh-mainnet')
                        expect(page.locator('#hedge-deployment')).to_have_value('lighter-rh-mainnet')
                        assert (root/'vault-1'/'key.json').exists()
                    assert not server.service.status()['trading_enabled']
                    assert not (root/'worker').exists()
                    assert not errors, errors
                finally:
                    browser.close()
                (out/'results.json').write_text(json.dumps({'scenario':scenario,'passed':True,'page_errors':errors}))
                print(json.dumps({'scenario':scenario,'passed':True}))
        finally:
            resume.set()
            server.shutdown()
            server.server_close()
            thread.join(3)


if __name__ == '__main__':
    main()
