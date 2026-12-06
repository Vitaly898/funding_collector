"""Default UI → authenticated automatic Core/RH fees → two real offline SDK steps.

Dummy keys and synthetic exchange transport only. No real account acceptance.
"""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from decimal import Decimal as D
from unittest.mock import patch

from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import initialize_owner
from tests_fc.server_cost_sdk_probe import configuration, reader, session_factory
from tests_fc.stepwise_sdk_probe import public
from tests_fc.test_supervised import PASSWORD
from playwright.sync_api import sync_playwright, expect

OUT = Path(os.environ['MARKET_BROWSER_OUT'])


def signer_orders(root):
    result = []
    for n in (0, 1):
        with sqlite3.connect((root / f'signer-{n}' / 'orders.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            result.append(dict(db.execute('SELECT id,request FROM orders').fetchall()))
    return result


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    requests, errors, checks = [], [], []
    def service(root):
        return LiveService(root, session_factory=session_factory, public_reader=reader)
    with tempfile.TemporaryDirectory(prefix='synthetic-', dir=OUT) as temp:
        config, keys = configuration(Path(temp))
        root = Path(temp) / 'private'
        initialize_owner(root, 'synthetic-owner-password')
        with patch('funding_collector.live_markets.public_adapter', public):
            server = make_server(root, port=0, service_factory=service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        executable_path='/opt/hermes/tools/chromium-1208/chrome-linux64/chrome',
                        headless=True, args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu',
                                            '--disable-extensions', '--no-zygote', '--single-process',
                                            '--js-flags=--max-old-space-size=128'])
                    try:
                        page = browser.new_page(viewport=dict(width=1440, height=1100))
                        page.set_default_timeout(30000)
                        page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(server.origin + '/') else r.abort())
                        page.route_web_socket('**/*', lambda ws: ws.close())
                        page.on('request', lambda r: requests.append(r.url))
                        page.on('pageerror', lambda e: errors.append(str(e)))
                        page.goto(server.origin)
                        page.locator('#login [name=password]').fill('synthetic-owner-password')
                        page.locator('#login button').click()
                        expect(page.locator('#workspace')).to_be_visible()
                        page.evaluate("document.querySelector('.badge').textContent='SYNTHETIC · LOCALHOST';document.querySelector('#strategy-title').textContent='SYNTHETIC · новая стратегия'")
                        page.locator('#prepare-connections').click()
                        for n, leg in enumerate(config['legs']):
                            page.locator('#create-connection').click()
                            expect(page.locator('#connection-slot')).to_have_value(str(n))
                            page.locator(f'#connection-deployment-{n}').select_option(leg['identity']['deployment'])
                            for name in ('account', 'api_key_index'):
                                page.locator(f'#leg-{n} [name={name}]').fill(str(leg['identity'][name]))
                            form = page.locator(f'#setup-{n}')
                            form.locator('[name=secret]').fill(keys[n])
                            form.locator('[name=passphrase]').fill(PASSWORD)
                            with page.expect_response('**/api/live/prepare') as response:
                                form.locator('button').click()
                            assert response.value.status == 200
                            expect(page.locator(f'#leg-{n} [name=signer]')).to_have_value(leg['identity']['signer'])
                        checks.append('actual accounts-first encrypted prepare; no fee reads or orders')
                        assert all(v['automatic_ready'] for v in server.service.status()['vaults'])
                        page.reload()
                        expect(page.locator('#workspace')).to_be_visible()
                        checks.append('new encrypted keys ready after reload without unlock-runtime')
                        page.locator('#tab-trade').click()
                        page.locator('#new-strategy').click()
                        for n, leg in enumerate(config['legs']):
                            page.locator('#hedge-deployment' if n else '#primary-deployment').select_option(leg['identity']['deployment'])
                            expect(page.locator(f'#pair-select-{n} option[value=DOGE]')).to_have_count(1)
                            page.locator(f'#pair-select-{n}').select_option('DOGE')
                        assert page.locator('#stepwise-enabled').count() == 0
                        for name in ('maker_fee_bps', 'taker_fee_bps', 'reserve_bps', 'min_entry_edge_bps', 'offset_pct', 'protection_bps'):
                            assert page.locator(f'#config [name={name}]').count() == 0
                        for name, value in dict(quantity='.04', per_order_step='.02', label='synthetic-stepwise').items():
                            page.locator(f'#config [name={name}]').fill(value)
                        page.locator('#quote').click()
                        expect(page.locator('#save-config')).to_be_enabled()
                        assert all(not v for v in page.locator('input[type=password]').evaluate_all('es=>es.map(e=>e.value)'))
                        for width, height, name in ((1440, 1100, 'desktop'), (390, 844, 'mobile')):
                            page.set_viewport_size(dict(width=width, height=height))
                            page.locator('#strategy-modal').evaluate('e=>e.scrollTop=0')
                            assert page.locator('#strategy-modal').evaluate('e=>e.scrollWidth<=e.clientWidth')
                            page.screenshot(path=str(OUT / f'synthetic-controls-{name}.png'))
                        page.set_viewport_size(dict(width=1440, height=1100))
                        with page.expect_response('**/api/live/configure') as response:
                            page.locator('#save-config').click()
                        assert response.value.status == 200
                        payload = json.loads(response.value.request.post_data)['config']
                        assert payload['version'] == 2
                        assert set(payload['intent']['stepwise']) == {'mode', 'total_target', 'per_order_step', 'max_steps'}
                        assert payload['intent']['stepwise']['per_order_step'] == '.02'
                        assert server.service.status()['entry_cost_policy']['state'] == 'UNRESOLVED'
                        assert not (root / 'worker').exists() and not (root / 'signer-0').exists()
                        checks.append('default form without mode/cost inputs; short v2 request; unresolved configure no SDK')
                        assert page.locator('#strategy-detail,#arming,#check,#start').count() == 0
                        page.locator('#strategy-list').get_by_role('button', name='Запустить', exact=True).click()
                        modal = page.locator('#launch-modal')
                        expect(modal).to_be_visible()
                        expect(modal.get_by_role('heading', name='Подтверждаешь запуск?', exact=True)).to_be_visible()
                        confirm = modal.get_by_role('checkbox', name='Открытых позиций нет', exact=True)
                        expect(confirm).not_to_be_checked()
                        expect(modal.get_by_role('button', name='Запустить', exact=True)).to_be_disabled()
                        assert not (root / 'worker').exists() and not (root / 'signer-0').exists()
                        assert modal.locator('input[type=password]').count() == 0
                        page.screenshot(path=str(OUT / 'synthetic-launch-desktop.png'))
                        confirm.check()
                        with page.expect_response('**/api/live/launch', timeout=60000) as response:
                            modal.get_by_role('button', name='Запустить', exact=True).click()
                        assert response.value.status == 200
                        assert json.loads(response.value.request.post_data) == dict(
                            strategy_id=payload['intent']['id'], positions_flat_confirmed=True)
                        resolved = server.service.status()['entry_cost_policy']
                        assert resolved['state'] == 'VERIFIED'
                        assert resolved['policy']['pricing_rule'] == 'OWN_VENUE_OFFSET_V1'
                        assert resolved['policy']['maker_offset_bps'] == '10'
                        expect(page.locator('#strategy-list')).to_contain_text('Исполнено', timeout=60000)
                        checks.append('one modal consent → fresh authenticated SDK preflight → own-venue offset policy → actual guarded SDK worker')
                        deadline = time.monotonic() + 5
                        while server.service.status()['running'] and time.monotonic() < deadline:
                            time.sleep(.05)
                        state = server.service.status()
                        assert not state['running'] and not state['trading_enabled']
                        with sqlite3.connect((root / 'worker' / 'orders.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
                            durable = json.loads(db.execute('SELECT data FROM tasks WHERE id=?', (payload['intent']['id'],)).fetchone()[0])
                        assert len(durable['children']) == 2 and durable['status'] == 'COMPLETED_CONFIRMED'
                        orders = signer_orders(root)
                        for index, child in enumerate(durable['children']):
                            assert child['step'] == index and child['status'] == 'COMPLETED_CONFIRMED'
                            assert D(child['primary_filled']) == D(child['hedge_filled']) == D('.02')
                            for n, role in enumerate(('primary', 'hedge')):
                                order = json.loads(orders[n][child['orders'][role]['client_id']])
                                assert D(order['quantity']) == D('.02')
                                assert order['side'] == ('buy' if n == 0 else 'sell')
                                assert order['kind'] == ('LIMIT' if n == 0 else 'MARKET')
                        assert all(len(rows) == 2 for rows in orders)
                        s = state['state']
                        assert 'children' not in s and 'orders' not in s and 'scope' not in s
                        assert D(s['primary_filled']) == D(s['hedge_filled']) == D('.04') and D(s['residual_base']) == 0
                        events = [row['event'] for row in s['journal']]
                        assert events.count('child_priced') == 2 and events.count('child_hedged_next_step') == 1
                        for leg in ('primary', 'hedge'):
                            fills = s['fills'][leg]
                            assert len(fills) == 2
                            quantity = sum((D(f['quantity']) for f in fills), D(0))
                            notional = sum((D(f['quantity']) * D(f['price']) for f in fills), D(0))
                            assert D(s['analytics'][leg]['average_price']) == notional / quantity
                            assert s['analytics'][leg]['realized_pnl'] is None
                        assert all(not v for v in page.locator('input[type=password]').evaluate_all('es=>es.map(e=>e.value)'))
                        page.locator('#tab-trade').click()
                        page.locator('#strategy-list').scroll_into_view_if_needed()
                        assert state['runtime_unlock']['ready'] is False
                        page.screenshot(path=str(OUT / 'synthetic-complete-desktop.png'), full_page=True)
                        page.set_viewport_size(dict(width=390, height=844))
                        page.screenshot(path=str(OUT / 'synthetic-complete-mobile.png'), full_page=True)
                        time.sleep(1)
                        assert signer_orders(root) == orders
                        page.locator('#logout').click()
                        expect(page.locator('#workspace')).to_be_hidden()
                        assert signer_orders(root) == orders
                        assert all(u.startswith(server.origin + '/') for u in requests) and not errors
                        assert page.evaluate('localStorage.length+sessionStorage.length') == 0
                        checks.append('two real offline SDK steps with proof/budgets, average prices, zero residual and no extra orders')
                        (OUT / 'state.json').write_text(json.dumps(s, indent=2))
                    finally:
                        browser.close()
                result = dict(checks=checks, passed=len(checks), page_errors=errors,
                              mode='ACTUAL_CORE_RH_SDK_SYNTHETIC_AUTH_FEES_AND_TRANSPORT_NO_REAL_ACCOUNT')
                (OUT / 'results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
                print(json.dumps(result, ensure_ascii=False))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(3)


if __name__ == '__main__':
    main()
