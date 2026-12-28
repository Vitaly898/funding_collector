"""Local UI acceptance with synthetic credentials and public books."""
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from funding_collector.live_web import make_server
from funding_collector.live_strategies import StrategyService
from funding_collector.web_auth import initialize_owner
from tests_fc.browser_market_picker import choose_market, fill_manual_targets
from tests_fc.stepwise_sdk_probe import public, reader
from tests_fc.test_supervised import PASSWORD


def main():
    with tempfile.TemporaryDirectory() as temp, patch('funding_collector.live_markets.public_adapter', public):
        root = Path(temp).resolve()
        initialize_owner(root, PASSWORD)
        server = make_server(root, port=0, service_factory=lambda r: StrategyService(r, public_reader=reader))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for n, dep in enumerate(('lighter-core-mainnet', 'lighter-rh-mainnet')):
                server.service.prepare(n, dep, '123', 4, ('04' if not n else '05')*40, PASSWORD)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
                page = browser.new_page()
                page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
                page.route('**/api/live/spread-history?*',lambda r:r.fulfill(status=409,json={}))
                page.route('**/api/live/launch',lambda r:r.fulfill(status=409,json={'error':'runtime_locked'}))
                page.route_web_socket('**/*', lambda ws: ws.close())
                page.goto(server.origin)
                page.locator('#login [name=password]').fill(PASSWORD)
                page.locator('#login button').click()
                page.locator('#tab-connections').click()
                expect(page.locator('.connection-card')).to_have_count(2)
                page.locator('#create-connection').click()
                page.locator('#connection-deployment-0').select_option('entropy-mainnet-io')
                page.locator('#leg-0 [name=account]').fill('0x'+'11'*20)
                page.locator('#setup-0 [name=secret]').fill('01'*32)
                page.locator('#setup-0 [name=passphrase]').fill(PASSWORD)
                page.locator('#setup-0 button').click()
                expect(page.locator('.connection-card')).to_have_count(3)
                page.reload()
                page.locator('#new-strategy').click()
                page.locator('#primary-deployment').select_option('entropy-mainnet-io')
                page.locator('#hedge-deployment').select_option('lighter-core-mainnet')
                choose_market(page,0,'io:OAI')
                choose_market(page,1,'DOGE')
                page.locator('#config [name=notional_usd]').fill('3011')
                page.locator('#config [name=order_notional_usd]').fill('3011')
                fill_manual_targets(page)
                expect(page.locator('#save-config')).to_be_disabled()
                page.locator('#create-flat-confirmed').check()
                expect(page.locator('#save-config')).to_be_enabled()
                page.locator('#save-config').click()
                expect(page.locator('#strategy-modal')).to_be_hidden()
                expect(page.locator('#message')).to_contain_text('Стратегия создана')
                expect(page.locator('#message')).to_contain_text('готовность ключей')
                assert [s.identity.deployment for s in server.service._config.specs] == [
                    'entropy-mainnet-io', 'lighter-core-mainnet']
                assert not (root/'worker').exists()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    main()
