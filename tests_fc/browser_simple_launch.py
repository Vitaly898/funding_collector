"""Localhost real assets/auth/HTTP handler, synthetic status + intercepted mutations.

UI acceptance only: no exchange SDK, orders, private account I/O or real credentials.
Run serially: MARKET_BROWSER_OUT=/path python -m tests_fc.browser_simple_launch
The parent owns browser execution; this file is not an exchange acceptance test.
"""
import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit

from funding_collector.live_web import make_server
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import initialize_owner
from playwright.sync_api import sync_playwright, expect

OUT = Path(os.environ.get('MARKET_BROWSER_OUT', '/opt/data/workspace/funding-qa/evidence/simple-launch/browser'))
OWNER = 'synthetic-owner-password'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    row = dict(mode='LIVE', running=False, state=None, checked=False, trading_enabled=False,
               connections=[dict(deployment=d,account=str(100+n),signer='synthetic-hidden',api_key_index=3) for n,d in enumerate(('lighter-core-mainnet','lighter-rh-mainnet'))],
               vaults=[dict(configured=True,automatic_ready=True) for _ in range(2)], runtime_unlock=dict(ready=False, expires_at=None),
               strategies=[dict(id='synthetic-a', status='CONFIGURED', intent=dict(side='buy', quantity='.2'),
                                legs=[dict(deployment='lighter-core-mainnet', symbol='ETH'),
                                      dict(deployment='lighter-rh-mainnet', symbol='ETH')]),
                           dict(id='synthetic-b', status='CONFIGURED', intent=dict(side='sell', quantity='.2'),
                                legs=[dict(deployment='lighter-core-mainnet', symbol='BTC'),
                                      dict(deployment='lighter-rh-mainnet', symbol='BTC')])])
    checks, errors, calls, pending = [], [], [], []
    defer_launch = False

    def service(root):
        instance = LiveService(root)
        # Explicit UI fixture seam, never represented as backend execution evidence.
        instance.status = lambda **kwargs: copy.deepcopy(row)
        instance.entry_sources = lambda: dict(version=1, read_only=True, sources={})
        return instance

    with tempfile.TemporaryDirectory(prefix='synthetic-ui-', dir=OUT) as temp:
        initialize_owner(Path(temp), OWNER)
        server = make_server(Path(temp), port=0, service_factory=service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path=os.environ.get('CHROMIUM_PATH', '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'),
                    headless=True, args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu',
                                         '--disable-extensions', '--no-zygote', '--single-process',
                                         '--js-flags=--max-old-space-size=64'])
                try:
                    page = browser.new_page(viewport=dict(width=1440, height=1100))
                    page.set_default_timeout(10000)
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.route_web_socket('**/*', lambda ws: ws.close())

                    def network(route):
                        request = route.request
                        url = urlsplit(request.url)
                        if not request.url.startswith(server.origin+'/'):
                            route.abort()
                            return
                        path = url.path
                        if path in ('/api/live/launch', '/api/live/delete-strategy', '/api/live/unlock-runtime', '/api/live/lock'):
                            assert request.method == 'POST'
                            assert request.headers.get('x-csrf-token')
                            body = request.post_data_json
                            # Never retain passphrases in evidence.
                            calls.append(dict(path=path, body=body if path != '/api/live/unlock-runtime' else {'passphrases_count': len(body['passphrases'])}))
                            if path.endswith('/launch'):
                                assert body == dict(strategy_id='synthetic-a', positions_flat_confirmed=True)
                                if defer_launch:
                                    pending.append(route)
                                    return
                                row['running'] = True
                                next(s for s in row['strategies'] if s['id']==body['strategy_id'])['status']='RUNNING'
                                row['runtime_unlock'] = dict(ready=False, expires_at=None)
                            elif path.endswith('/delete-strategy'):
                                assert body == dict(strategy_id='synthetic-b', confirmed=True)
                                row['strategies'] = [s for s in row['strategies'] if s['id'] != body['strategy_id']]
                            elif path.endswith('/unlock-runtime'):
                                assert len(body['passphrases']) == 2
                                row['runtime_unlock'] = dict(ready=True, expires_at=time.time()+300)
                                row['vaults'] = [dict(configured=True,automatic_ready=True) for _ in range(2)]
                            else:
                                assert body == {}
                                row['running'] = False
                            route.fulfill(status=200, json=copy.deepcopy(row))
                        elif request.method == 'POST' and path not in ('/api/auth/login', '/api/auth/logout'):
                            route.abort()
                            raise AssertionError('Unexpected mutation: '+path)
                        else:
                            route.continue_()

                    page.route('**/*', network)

                    def snapshot(name):
                        assert page.url.startswith(server.origin)
                        assert page.locator('input[type=password]').evaluate_all('es=>es.every(e=>e.value === "")')
                        page.evaluate("""() => {
                          let mark=document.getElementById('qa-watermark');
                          if(!mark){mark=document.createElement('p');mark.id='qa-watermark';}
                          mark.textContent='SYNTHETIC · LOCALHOST · UI fixture, not live trading';
                          mark.style.cssText='color:#f4b2a1;font:11px monospace;padding:6px;overflow-wrap:anywhere';
                          (document.querySelector('dialog[open]') || document.querySelector('header')).append(mark);
                        }""")
                        page.screenshot(path=str(OUT/(name+'.png')))

                    def login():
                        page.locator('#login [name=password]').fill(OWNER)
                        page.locator('#login button').click()
                        expect(page.locator('#strategy-list .strategy-card')).to_have_count(len(row['strategies']))
                        expect(page.locator('#message')).not_to_contain_text('Выполняется')

                    page.goto(server.origin)
                    login()
                    first = page.locator('#strategy-list .strategy-card').first
                    second = page.locator('#strategy-list .strategy-card').nth(1)
                    expect(first.get_by_role('button', name='Запустить', exact=True)).to_be_enabled()
                    expect(first.get_by_role('button', name='Удалить', exact=True)).to_be_enabled()
                    snapshot('desktop-list')
                    page.locator('#entry-sources summary').click()
                    page.locator('#refresh-entry-sources').click()
                    expect(page.locator('#entry-sources-host .entry-source')).to_have_count(2)
                    checks.append('real auth/status/assets and read-only source panel')

                    first.get_by_role('button', name='Запустить', exact=True).click()
                    expect(page.locator('#launch-modal')).to_be_visible()
                    expect(page.locator('#positions-flat')).not_to_be_checked()
                    expect(page.locator('#confirm-launch')).to_be_disabled()
                    assert not calls
                    snapshot('desktop-confirm-unchecked')
                    page.locator('#cancel-launch').click()
                    expect(page.locator('#launch-modal')).not_to_be_visible()
                    first.get_by_role('button', name='Запустить', exact=True).click()
                    page.keyboard.press('Escape')
                    expect(page.locator('#launch-modal')).not_to_be_visible()
                    checks.append('read-only opening; required unchecked consent; Cancel/Escape')

                    second.get_by_role('button', name='Удалить', exact=True).click()
                    expect(page.locator('#delete-modal')).to_contain_text('Ордера и позиции на биржах не изменятся.')
                    snapshot('desktop-delete')
                    page.locator('#cancel-delete').click()
                    assert not calls
                    second.get_by_role('button', name='Удалить', exact=True).click()
                    page.locator('#confirm-delete').click()
                    expect(page.locator('#strategy-list .strategy-card')).to_have_count(1)
                    checks.append('delete Cancel read-only; confirmed exact ID removal')

                    first.get_by_role('button', name='Запустить', exact=True).click()
                    page.locator('#positions-flat').check()
                    page.locator('#confirm-launch').click()
                    expect(first.get_by_role('button', name='Остановить', exact=True)).to_be_visible()
                    expect(first.get_by_role('button', name='Удалить', exact=True)).to_be_disabled()
                    assert len([c for c in calls if c['path'].endswith('/launch')]) == 1
                    snapshot('desktop-running')
                    first.get_by_role('button', name='Остановить', exact=True).click()
                    expect(first.get_by_role('button', name='Запустить', exact=True)).to_be_visible()
                    expect(first).to_contain_text('Остановлена')
                    checks.append('single exact launch payload; running Delete disabled; card Stop locks and shows stopped status')

                    first.get_by_role('button', name='Запустить', exact=True).click()
                    expect(page.locator('#launch-connections')).to_be_hidden()
                    page.locator('#positions-flat').check()
                    expect(page.locator('#confirm-launch')).to_be_enabled()
                    page.locator('#cancel-launch').click()
                    assert not [c for c in calls if c['path'].endswith('/unlock-runtime')]
                    row['vaults'] = [dict(configured=True,automatic_ready=False) for _ in range(2)]
                    page.reload();expect(page.locator('#workspace')).to_be_visible()
                    first.get_by_role('button', name='Запустить', exact=True).click()
                    expect(page.locator('#launch-connections')).to_be_visible()
                    page.locator('#positions-flat').check()
                    expect(page.locator('#confirm-launch')).to_be_disabled()
                    page.locator('#launch-connections').click()
                    expect(page.locator('#connections')).to_be_visible()
                    expect(page.locator('#launch-modal')).not_to_be_visible()
                    snapshot('desktop-connections-locked')
                    form = page.locator('#runtime-unlock')
                    for field in ('primary_passphrase', 'hedge_passphrase'):
                        form.locator('[name='+field+']').fill('synthetic-unlock-passphrase')
                    form.locator('button[type=submit]').click()
                    expect(page.locator('#connection-migration-modal')).to_be_hidden()
                    expect(page.locator('#migrate-connections')).to_be_hidden()
                    assert page.locator('input[type=password]').evaluate_all('es=>es.every(e=>!e.value)')
                    checks.append('automatic relaunch readiness without unlock; explicit one-time legacy migration; fields cleared')

                    page.locator('#tab-trade').click()
                    page.set_viewport_size(dict(width=390, height=844))
                    snapshot('mobile-list')
                    first.get_by_role('button', name='Запустить', exact=True).click()
                    expect(page.locator('#positions-flat')).not_to_be_checked()
                    snapshot('mobile-confirm-unchecked')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.locator('#positions-flat').check()
                    defer_launch = True
                    page.locator('#confirm-launch').click()
                    expect(page.locator('#confirm-launch')).to_be_disabled()
                    page.wait_for_function("document.querySelector('#launch-message').textContent.includes('Проверка')")
                    assert len(pending) == 1
                    # Native modal blocks a pointer to the outside logout button; exercise
                    # the real handler directly to represent auth revocation during request.
                    page.locator('#logout').evaluate('button=>button.click()')
                    expect(page.locator('#login-panel')).to_be_visible()
                    for id_ in ('launch-modal', 'delete-modal'):
                        expect(page.locator('#'+id_)).not_to_be_visible()
                    expect(page.locator('#strategy-list')).to_be_empty()
                    expect(page.locator('#entry-sources-host')).to_be_empty()
                    assert page.locator('input[type=password]').evaluate_all('es=>es.every(e=>!e.value)')
                    pending.pop().fulfill(status=200, json=copy.deepcopy(row))
                    page.wait_for_timeout(100)
                    expect(page.locator('#strategy-list')).to_be_empty()
                    snapshot('mobile-logout-late-response')
                    checks.append('mobile bounds; pending double-submit disabled; logout fences late result and clears dialogs/cache/sources/secrets')
                    assert not errors, errors
                    assert page.evaluate('localStorage.length === 0 && sessionStorage.length === 0')
                    (OUT/'report.json').write_text(json.dumps(dict(lane='synthetic UI only; real HTTP auth/assets/status; mutations intercepted before network', checks=checks, calls=calls, pageerrors=errors), ensure_ascii=False, indent=2))
                finally:
                    browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
    print(json.dumps(dict(result='PASS', checks=checks, evidence=str(OUT)), ensure_ascii=False))


if __name__ == '__main__':
    main()
