"""Offline browser check: python -m tests_fc.spread_graph_browser (CHROMIUM_PATH optional)."""
import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import expect, sync_playwright

from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import initialize_owner
from tests_fc.test_live_web_http import login


@contextmanager
def history_server():
    """Run the authenticated history endpoint with a venue limited to 500 candles."""
    def candles(venue, symbol, start, end):
        if symbol == 'NOBARS':
            raise ValueError('Public candles unavailable')
        if symbol == 'NARROW':
            return {end-(499-i)*900: Decimal(100)+Decimal(('-.0124','.0183','-.003')[i%3]) for i in range(500)}
        return {end - (499 - i) * 900: Decimal(100) + (
            Decimal(('0.1', '0.3', '0')[i % 3]) if symbol == 'SHORT' else 0)
                for i in range(500)}

    with TemporaryDirectory() as path:
        root = Path(path).resolve()
        initialize_owner(root, 'synthetic-owner-password')
        server = make_server(root, port=0, service_factory=LiveService)
        server.service._candle_history._load = candles
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            cookie, _ = login(server)
            yield server.origin, cookie
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


def main():
    assets = Path(__file__).resolve().parents[1] / 'funding_collector/live_ui'
    venues = ['lighter-core-mainnet', 'lighter-rh-mainnet']
    identities = [dict(deployment=v, account=str(i), signer='synthetic', api_key_index=3)
                  for i, v in enumerate(venues, 1)]
    catalog = [*identities, dict(identities[0], account='3')]
    strategies = []
    history = []
    errors = []
    unavailable = False
    delayed = []
    delay_history = False

    def offline(route):
        url = urlsplit(route.request.url)
        path = url.path
        if url.netloc != urlsplit(origin).netloc:
            return route.abort()
        if path in ('/', '/style.css', '/app.js', '/ws-prices.js', '/caret.svg'):
            return route.fulfill(path=assets / (path.strip('/') or 'index.html'))
        if path == '/api/auth/status':
            data = dict(authenticated=True, csrf_token='fixture')
        elif path == '/api/live/status':
            data = dict(mode='LIVE', strategies=strategies, running=False, state=None, connections=identities,
                        connection_catalog=catalog, vaults=[dict(configured=True)] * 2)
        elif path.startswith('/api/live/markets/'):
            symbol = 'LONG' if path.endswith(venues[0]) else 'SHORT'
            data = dict(markets=[dict(symbol=symbol, label=symbol, supported=True, asset_id=1)])
            if symbol == 'SHORT':
                data['markets'].append(dict(symbol='NOBARS', label='NOBARS', supported=True, asset_id=2))
                data['markets'].append(dict(symbol='NARROW', label='NARROW', supported=True, asset_id=3))
        elif path == '/api/live/spread-history':
            query = dict(parse_qsl(url.query))
            history.append(query)
            if unavailable:
                return route.fulfill(status=409, json={})
            if delay_history:
                delayed.append(route)
                return
            return route.continue_()
        elif path == '/api/live/quote':
            data = dict(observed_at=time.time(), max_age_seconds=60,
                        sizing=dict(status='ready'))
        elif path == '/api/live/price':
            return route.fulfill(status=409, json={})
        else:
            errors.append(f'unexpected request: {path}')
            return route.abort()
        route.fulfill(json=data)

    with history_server() as (origin, cookie), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        page = browser.new_page(viewport=dict(width=1100, height=800))
        page.set_default_timeout(4000)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', offline)
        page.route_web_socket('**/*', lambda ws: ws.close())
        name, value = cookie.split('=', 1)
        page.context.add_cookies([dict(name=name, value=value, url=origin)])
        page.goto(origin)
        page.locator('#new-strategy').click()
        entry = page.locator('[name=history_entry_pct]')
        exit_target = page.locator('[name=history_exit_pct]')
        expect(page.locator('#auto-spread-status')).to_have_count(0)
        left, right = entry.bounding_box(), exit_target.bounding_box()
        assert left['y'] == right['y'] and left['x'] + left['width'] <= right['x']
        page.set_viewport_size(dict(width=390, height=800))
        top, bottom = entry.bounding_box(), exit_target.bounding_box()
        assert top['x'] == bottom['x'] and top['y'] + top['height'] <= bottom['y']
        page.set_viewport_size(dict(width=1100, height=800))
        for n, symbol in enumerate(['LONG', 'SHORT']):
            search = page.locator(f'#market-search-{n}')
            search.fill(symbol)
            search.press('ArrowDown')
            search.press('Enter')
        expect(page.locator('#pair-history-chart')).to_be_visible()
        expect(page.locator('#pair-history-legend')).to_contain_text('UTC')
        expect(page.locator('[data-history-days="1"]')).to_have_attribute('aria-pressed','true')
        assert history[-1]['period_days'] == '1'
        expect(page.locator('#pair-history-summary, #pair-return-stats')).to_have_count(0)
        assert float(entry.input_value()) == .18 and float(exit_target.input_value()) == 0
        assert entry.bounding_box()['y'] == exit_target.bounding_box()['y']
        page.locator('[data-history-days="7"]').click()
        expect(page.locator('#pair-history-chart')).to_be_visible()
        assert history[-1]['period_days'] == '7'
        expect(page.locator('#auto-spread-targets')).to_have_count(0)
        assert float(entry.input_value()) == .18 and float(exit_target.input_value()) == 0
        entry.fill('0.9')
        exit_target.fill('0.7')
        account = page.locator('#primary-deployment')
        delay_history = True
        account.select_option(index=account.evaluate("el=>Array.from(el.options).findIndex(o=>o.identity?.account==='3')"))
        search = page.locator('#market-search-0')
        search.fill('LONG')
        search.press('ArrowDown')
        search.press('Enter')
        expect(entry).to_have_value('')
        expect(exit_target).to_have_value('')
        entry.fill('0.25')
        assert len(delayed) == 1
        delay_history = False
        delayed.pop().continue_()
        expect(page.locator('#pair-history-chart')).to_be_visible()
        assert history[-1]['primary_account'] == '3'
        volume = page.locator('[name=notional_usd]')
        estimate = page.locator('#pair-spread-estimate')
        assert float(entry.input_value()) == .25 and float(exit_target.input_value()) == 0
        volume.fill('1000')
        expect(estimate).to_contain_text('2,50')
        entry.fill('0.2')
        expect(estimate).to_contain_text('2,00')
        volume.fill('500')
        expect(estimate).to_contain_text('1,00')
        exit_target.fill('0.4')
        expect(estimate).to_contain_text('1,00')
        for days in [7, 1]:
            page.locator(f'[data-history-days="{days}"]').click()
            expect(page.locator(f'[data-history-days="{days}"]')).to_have_attribute('aria-pressed','true')
            expect(page.locator('#pair-history-chart')).to_be_visible()
            expect(page.locator('#pair-history-status')).to_have_text('')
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
        expect(estimate).to_contain_text('Разница при спреде входа')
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
        entry.fill('0.2')
        expect(estimate).to_contain_text('1,00')
        unavailable = False
        retry = page.get_by_role('button', name='Повторить загрузку свечей')
        retry.click()
        expect(page.locator('#pair-history-chart')).to_be_visible()
        expect(retry).to_be_hidden()
        expect(entry).to_have_value('0.2')
        expect(exit_target).to_have_value('0')
        search = page.locator('#market-search-1')
        search.fill('NARROW')
        search.press('ArrowDown')
        search.press('Enter')
        expect(estimate).to_contain_text('ход 0,03%, комиссии с запасом ≈ 0,18%')
        assert float(entry.input_value()) == .018 and float(exit_target.input_value()) == -.012
        search.fill('NOBARS')
        search.press('ArrowDown')
        search.press('Enter')
        expect(page.locator('#pair-history-status')).to_have_text('Не удалось загрузить свечи.')
        expect(entry).to_have_value('')
        expect(exit_target).to_have_value('')
        expect(estimate).to_have_text('Разница по спреду входа: —')
        strategies.append(dict(id='saved', status='ENTRY_FINISHED', analytics={},
                               intent=dict(id='saved', side='buy', quantity='1', stepwise=dict(
                                   mode='DN_PRIVATE_INDEPENDENT_V1', entry_target_bps='35', exit_target_bps='-1')),
                               legs=[dict(deployment=id_['deployment'], identity=id_, symbol=symbol, asset_id=1)
                                     for id_, symbol in zip(identities, ('LONG', 'SHORT'))]))
        page.reload()
        page.get_by_role('button', name='Перезапустить').click()
        expect(page.locator('#pair-history-chart')).to_be_visible()
        expect(entry).to_have_value('0.35')
        expect(exit_target).to_have_value('-0.01')
        assert 'primary_account' not in history[-1]
        browser.close()
        assert not errors, errors


if __name__ == '__main__':
    main()
