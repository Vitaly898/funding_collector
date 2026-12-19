"""Exercise the actual strategy form in Chromium with fully intercepted HTTP/WS."""
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


UI = Path(__file__).resolve().parents[1] / 'funding_collector/live_ui'
ORIGIN = 'http://127.0.0.1:9417'
LONG = 'entropy-mainnet-io'
SHORT = 'extended-mainnet-starknet'


def main():
    accounts = [
        dict(deployment=LONG, account='long A', signer='synthetic-A'),
        dict(deployment=SHORT, account='short B', signer='synthetic-B'),
        dict(deployment=LONG, account='long C', signer='synthetic-C'),
    ]
    markets = {
        LONG: [dict(symbol='io:OLD', label='Nvidia retired', supported=False, asset_id=0),
               dict(symbol='io:NVDA', label='Nvidia', supported=True, asset_id=7)],
        SHORT: [dict(symbol='kPEPE', label='Pepe', supported=True, asset_id=15)],
    }
    state = dict(connections=accounts[:2], connection_catalog=accounts,
                 vaults=[dict(configured=True)] * 2, strategies=[], strategy_runs={})
    errors, unexpected, requests = [], [], []

    def handle(route):
        req = route.request
        path = urlparse(req.url).path
        requests.append((req.method, path))
        if req.url.startswith(ORIGIN + '/') and req.method == 'GET':
            if path in ['/', '/app.js', '/ws-prices.js', '/style.css', '/caret.svg']:
                return route.fulfill(path=UI / ('index.html' if path == '/' else path[1:]))
            if path == '/api/auth/status':
                return route.fulfill(json={'authenticated': True, 'csrf_token': 'fixture'})
            if path == '/api/live/status':
                return route.fulfill(json=state)
            if path.startswith('/api/live/markets/'):
                return route.fulfill(json={'markets': markets[path.split('/')[-1]]})
            if path == '/api/live/spread-history':
                return route.fulfill(json={'points': []})
            if path == '/api/live/price':
                return route.fulfill(status=503, json={'error': 'offline'})
        unexpected.append((req.method, path))
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        try:
            page = browser.new_page(viewport={'width': 1440, 'height': 850}, service_workers='block')
            page.route('**/*', handle)
            page.route_web_socket('**/*', lambda ws: ws.close())
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(ORIGIN)
            page.locator('#new-strategy').click()
            modal = page.locator('#strategy-modal')
            first, second = [page.locator(f'#market-search-{n}') for n in (0, 1)]
            normal_order = [page.locator(f'#pair-select-{n}') for n in (0, 1)]
            expect(first).to_be_enabled()
            expect(second).to_be_enabled()
            assert all(method == 'GET' for method, _ in requests), requests
            expect(page.locator('#primary-deployment option')).to_have_count(3)
            page.locator('#primary-deployment').select_option(index=2)
            page.locator('#market-search-button-1').click()
            page.locator('#market-list-1 [role=option]').click()
            expect(second).to_have_value('kPEPE')
            expect(second).to_be_focused()
            expect(second).to_have_attribute('aria-expanded', 'false')
            first.fill('nViD')
            expect(page.locator('#market-list-0 [aria-disabled=true]')).to_have_count(1)
            first.press('Enter')
            expect(normal_order[0]).to_have_value('')
            first.press('ArrowDown')
            expect(first).to_have_attribute('aria-activedescendant', 'market-list-0-1')
            first.press('Enter')
            expect(first).to_have_value('io:NVDA')
            expect(normal_order[0]).to_have_value('io:NVDA')
            expect(second).to_have_value('kPEPE')
            expect(page.locator('#extended-cap-note')).to_be_visible()
            page.locator('#config [name=side]').select_option('sell')
            expect(page.locator('.strategy-venue h2')).to_have_text(['Лонг', 'Шорт'])
            expect(normal_order[0]).to_have_value('kPEPE')
            expect(normal_order[1]).to_have_value('io:NVDA')
            expect(page.locator('#primary-deployment')).to_have_value(SHORT)
            assert page.locator('#hedge-deployment').evaluate('(e)=>e.selectedOptions[0].identity.account') == 'long C'
            expect(page.locator('.strategy-venue').first.get_by_role('combobox', name='Инструмент')).to_have_value('io:NVDA')
            page.locator('#config [name=side]').select_option('buy')
            expect(normal_order[0]).to_have_value('io:NVDA')
            expect(normal_order[1]).to_have_value('kPEPE')
            first.fill('absent')
            expect(normal_order[0]).to_have_value('')
            expect(page.locator('#market-search-status-0')).to_contain_text('Ничего не найдено')
            first.press('Escape')
            expect(modal).to_be_visible()
            expect(first).to_have_value('')
            expect(first).to_have_attribute('aria-expanded', 'false')
            first.fill('nvidia')
            first.press('Tab')
            expect(first).to_have_attribute('aria-expanded', 'false')
            expect(normal_order[1]).to_have_value('kPEPE')

            body = page.locator('#configuration')
            footer = page.locator('.strategy-footer')
            for width, height in ((1440, 850), (768, 640), (390, 844), (320, 568), (568, 320)):
                page.set_viewport_size(dict(width=width, height=height))
                box = modal.bounding_box()
                assert box == dict(x=0, y=0, width=width, height=height), box
                assert body.evaluate('(e)=>e.scrollWidth<=e.clientWidth')
                before = footer.bounding_box()
                body.evaluate('(e)=>e.scrollTop=e.scrollHeight')
                assert before == footer.bounding_box()
                assert before['y'] + before['height'] == height
                assert before['y'] > 0
                if width <= 390:
                    assert body.evaluate('(e)=>e.scrollTop>0')
                if out := os.environ.get('PAIR_PICKER_BROWSER_OUT'):
                    Path(out).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(out) / f'form-{width}.png'))
            page.locator('#cancel-strategy').click()
            expect(modal).to_be_hidden()
            expect(page.locator('#new-strategy')).to_be_focused()
            assert not errors, errors
            assert not unexpected, unexpected
        finally:
            browser.close()


if __name__ == '__main__':
    main()
