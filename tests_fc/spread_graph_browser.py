"""Offline browser check: python -m tests_fc.spread_graph_browser (CHROMIUM_PATH optional)."""
import os
from pathlib import Path
import time
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import expect, sync_playwright

from funding_collector.spread_analysis import analyze_spread


def main():
    assets = Path(__file__).resolve().parents[1] / 'funding_collector/live_ui'
    venues = ['lighter-core-mainnet', 'lighter-rh-mainnet']
    identities = [dict(deployment=v, account=str(i), signer='synthetic', api_key_index=3)
                  for i, v in enumerate(venues, 1)]
    series = [[1_800_000_000 + i * 900, [0.1, 0.3, 0][i % 3]] for i in range(7 * 96)]
    history = []
    errors = []
    unavailable = False
    quote_age = 0

    def offline(route):
        url = urlsplit(route.request.url)
        path = url.path
        if url.hostname != 'graph.test':
            return route.abort()
        if path in ('/', '/style.css', '/app.js', '/ws-prices.js', '/caret.svg'):
            return route.fulfill(path=assets / (path.strip('/') or 'index.html'))
        if path == '/api/auth/status':
            data = dict(authenticated=True, csrf_token='fixture')
        elif path == '/api/live/status':
            data = dict(mode='LIVE', strategies=[], running=False, state=None, connections=identities,
                        connection_catalog=identities, vaults=[dict(configured=True)] * 2)
        elif path.startswith('/api/live/markets/'):
            symbol = 'LONG' if path.endswith(venues[0]) else 'SHORT'
            data = dict(markets=[dict(symbol=symbol, label=symbol, supported=True, asset_id=1)])
        elif path == '/api/live/spread-history':
            query = dict(parse_qsl(url.query))
            history.append(query)
            if unavailable:
                return route.fulfill(status=409, json={})
            data = dict(source='exchanges', **analyze_spread(
                series, query['period_days'], query['history_entry_pct'], query['history_exit_pct']))
        elif path == '/api/live/quote':
            data = dict(funding_net_bps_hr='2.5', funding_observed_at=time.time() - quote_age,
                        observed_at=time.time(), max_age_seconds=60,
                        sizing=dict(status='ready'))
        elif path == '/api/live/price':
            return route.fulfill(status=409, json={})
        else:
            errors.append(f'unexpected request: {path}')
            return route.abort()
        route.fulfill(json=data)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        page = browser.new_page(viewport=dict(width=1100, height=800))
        page.set_default_timeout(4000)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', offline)
        page.route_web_socket('**/*', lambda ws: ws.close())
        page.goto('http://graph.test/')
        page.locator('#new-strategy').click()
        for n, symbol in enumerate(['LONG', 'SHORT']):
            search = page.locator(f'#market-search-{n}')
            search.fill(symbol)
            search.press('ArrowDown')
            search.press('Enter')
        expect(page.locator('#pair-history-chart')).to_be_visible()
        expect(page.locator('#pair-history-legend')).to_contain_text('UTC')
        expect(page.locator('#pair-history-summary')).to_contain_text('28 дн.')
        entry = page.locator('[name=history_entry_pct]')
        exit_target = page.locator('[name=history_exit_pct]')
        volume = page.locator('[name=notional_usd]')
        estimate = page.locator('#pair-spread-estimate')
        volume.fill('1000')
        page.locator('.strategy-extra > summary').click()
        page.locator('#quote').click()
        expect(estimate).to_contain_text('+26,00')
        volume.fill('500')
        expect(estimate).to_contain_text('+13,00')
        exit_target.fill('0.4')
        expect(estimate).to_contain_text('+11,00')
        for days in [7, 1]:
            page.locator(f'[data-history-days="{days}"]').click()
            expect(page.locator('#pair-history-summary')).to_contain_text(f'{days} дн.')
        expect(page.locator('#pair-return-stats')).to_contain_text('Недостаточно данных')
        slider = page.locator('#pair-spread-slider')
        slider.focus()
        slider.press('ArrowUp')
        assert float(entry.input_value()) > 0.2
        expect(slider).to_have_attribute('aria-valuenow', entry.input_value())
        handle = page.locator('#pair-exit-slider circle')
        handle.scroll_into_view_if_needed()
        box = handle.bounding_box()
        x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y + 16, steps=4)
        page.mouse.up()
        assert float(exit_target.input_value()) < 0.4
        expect(page.locator('#pair-exit-slider')).to_have_attribute('aria-valuenow', exit_target.input_value())
        exit_target.fill('100')
        assert not exit_target.evaluate("el=>el.checkValidity()")
        exit_target.fill('')
        expect(page.locator('#pair-exit-slider')).to_be_hidden()
        expect(estimate).to_contain_text('Сценарий до комиссий: нет данных')
        assert not exit_target.evaluate("el=>el.checkValidity()")
        unavailable = True
        exit_target.fill('0')
        page.set_viewport_size(dict(width=390, height=720))
        page.locator('[data-history-days="28"]').click()
        expect(page.locator('#pair-history-status')).to_contain_text('Не удалось')
        expect(entry).to_be_editable()
        expect(exit_target).to_be_editable()
        assert history[-1]['history_entry_pct'] == entry.input_value()
        assert history[-1]['history_exit_pct'] == '0'
        quote_age = 120
        page.locator('#quote').click()
        expect(estimate).to_contain_text('Фандинг за 4 дня при сохранении текущих ставок: нет данных')
        expect(estimate).to_contain_text('Сценарий до комиссий: нет данных')
        browser.close()
        assert not errors, errors


if __name__ == '__main__':
    main()
