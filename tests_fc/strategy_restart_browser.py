"""Verify edit and restart through the actual points card, using only mocked HTTP and WS."""
import os
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

from tests_fc.pair_picker_close_browser import ORIGIN, UI


def main():
    accounts = [dict(deployment=venue, account='123', signer=signer*64, api_key_index=4)
                for venue, signer in [('lighter-core-mainnet', '1'), ('lighter-rh-mainnet', '2')]]
    pairs = [[dict(symbol=symbol, asset_id=str(n)) for _ in accounts] for n, symbol in enumerate(('NVDA', 'ETH'))]
    schedule = dict(cycles=1, hold_min=5, hold_max=6, pause_min=1, pause_max=2)
    legs = [dict(deployment=a['deployment'], identity=a, **m) for a, m in zip(accounts, pairs[0])]
    intent = dict(id='previous', side='sell', quantity='1', stepwise=dict(
        mode='DN_PRIVATE_INDEPENDENT_V1', pricing_rule='POINTS_V1', total_target='1', per_order_step='1'))
    card = dict(id='previous', card_id='previous', run_number=1, intent=intent, status='ENTRY_FINISHED', legs=legs, analytics={},
                points_cycle=dict(cycle=1, total=1, pairs=pairs, schedule=schedule, hold_min=5, hold_max=6))
    state = dict(strategies=[card], connections=accounts, connection_catalog=accounts,
                 vaults=[dict(configured=True)]*2, strategy_runs={'previous': dict(state=None, running=False)})
    mutations, errors = [], []

    def handle(route):
        req, path = route.request, urlparse(route.request.url).path
        if req.url.startswith(ORIGIN + '/') and req.method == 'GET':
            if path in ['/', '/app.js', '/ws-prices.js', '/style.css', '/caret.svg']:
                return route.fulfill(path=UI / (path[1:] or 'index.html'))
            if path == '/api/auth/status':
                return route.fulfill(json=dict(authenticated=True, csrf_token='fixture'))
            if path == '/api/live/status':
                return route.fulfill(json=state)
            if path == '/api/live/points-cost':
                return route.fulfill(json=dict(series=dict(closed=0)))
            if path.startswith('/api/live/markets/'):
                return route.fulfill(json=dict(markets=[dict(**p[0], supported=True) for p in pairs]))
            if path == '/api/live/price':
                return route.fulfill(status=503, json={})
        if req.url.startswith(ORIGIN + '/') and req.method == 'POST':
            data = req.post_data_json
            mutations.append((path, data))
            if path == '/api/live/quote':
                market = next(p[0] for p in pairs if p[0]['symbol'] == data['primary_symbol'])
                return route.fulfill(json=dict(legs=[dict(**market, public_symbol=market['symbol'])]*2,
                                               sizing=dict(status='ready', quantity='1', order_quantity='.5')))
            if path == '/api/live/save-restart':
                config = data['configs'][0]
                card['restart_settings'] = dict(intent=config['intent'], legs=legs, schedule=data['schedule'],
                                                pairs=pairs, sizing_usd=config['sizing_usd'])
                return route.fulfill(json=state)
            if path == '/api/live/launch-points':
                new_id = 'next-series-cycle-1'
                card.update(id=new_id, name_id=data['strategy_id'], run_number=2,
                            intent=dict(data['configs'][0]['intent'], id=new_id))
                state['strategy_runs'] = {new_id:dict(state=None, running=False)}
                return route.fulfill(json=state)
        errors.append((req.method, path))
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
        page = browser.new_page(service_workers='block')
        page.route('**/*', handle)
        page.route_web_socket('**/*', lambda ws: ws.close())
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(ORIGIN)
        buttons = page.locator('#strategy-list')
        buttons.get_by_role('button', name='Редактировать').click()
        expect(page.locator('#points-pairs li')).to_have_count(2)
        expect(page.locator('[name=notional_usd]')).to_have_value('')
        page.locator('[name=notional_usd]').fill('200')
        page.locator('[name=order_notional_usd]').fill('50')
        page.locator('[name=cycles]').fill('2')
        assert not mutations
        page.get_by_role('button', name='Сохранить параметры').click()
        expect(page.locator('#strategy-modal')).to_be_hidden()
        assert [p.split('/')[-1] for p, _ in mutations] == ['quote', 'quote', 'save-restart']
        page.reload()
        original_card = page.locator('article[data-card-id="previous"]').element_handle()
        buttons.get_by_role('button', name='Перезапустить').click()
        expect(page.locator('[name=cycles]')).to_have_value('2')
        expect(page.locator('[name=order_notional_usd]')).to_have_value('50')
        expect(page.locator('#save-config')).to_be_disabled()
        page.locator('#create-flat-confirmed').check()
        page.locator('#save-config').click()
        expect(page.locator('#strategy-modal')).to_be_hidden()
        expect(buttons.locator('article')).to_have_count(1)
        expect(buttons).to_contain_text('прогон 2')
        assert original_card.evaluate("node => node === document.querySelector('#strategy-list article')")
        assert [p.split('/')[-1] for p, _ in mutations[3:]] == ['quote', 'quote', 'launch-points']
        launch = mutations[-1][1]
        assert launch['positions_flat_confirmed'] and launch['strategy_id'] != 'previous'
        assert launch['restart_of'] == 'previous'
        assert [c['legs'][0]['symbol'] for c in launch['configs']] == ['NVDA', 'ETH']
        assert launch['schedule']['cycles'] == 2
        assert not errors, errors
        browser.close()


if __name__ == '__main__':
    main()
