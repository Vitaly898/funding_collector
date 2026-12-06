"""Deferred loopback HTTP + real Chromium pointer/keyboard regression.

Synthetic public metadata only; no configure, credentials setup or orders.
Run from the worktree with PAIR_PICKER_BROWSER_OUT and offline-guard PYTHONPATH.
This module is explicit acceptance, not auto-discovered by pytest.
"""
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from funding_collector.live_web import make_server
from funding_collector.web_auth import initialize_owner
from tests_fc.test_dynamic_native import dynamic_adapters


def main():
    out = Path(os.environ['PAIR_PICKER_BROWSER_OUT'])
    out.mkdir(parents=True, exist_ok=True)
    checks, errors, requests, blocked = [], [], [], []
    passed = False
    with tempfile.TemporaryDirectory(dir=out) as temp, patch(
        'funding_collector.live_markets.public_adapter', dynamic_adapters
    ):
        root = Path(temp) / 'private'
        initialize_owner(root, 'synthetic-owner-password')
        server = make_server(root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=os.environ.get(
                        'CHROMIUM_PATH', '/opt/hermes/tools/chromium-1208/chrome-linux64/chrome'
                    ),
                    headless=True,
                    args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu',
                          '--no-zygote', '--single-process', '--js-flags=--max-old-space-size=64'],
                )
                try:
                    context = browser.new_context(viewport={'width': 1440, 'height': 1000},
                                                  service_workers='block')
                    page = context.new_page()
                    page.set_default_timeout(7000)

                    def guard(route):
                        req = route.request
                        local = req.url.startswith(server.origin + '/')
                        path = req.url.removeprefix(server.origin).split('?', 1)[0]
                        safe_get = path in ('/', '/app.js', '/style.css', '/ws-prices.js',
                                            '/api/auth/status', '/api/live/status', '/favicon.ico', '/caret.svg') or path.startswith('/api/live/markets/')
                        if not local or not (req.method == 'GET' and safe_get or
                                             req.method == 'POST' and path == '/api/auth/login'):
                            blocked.append({'method': req.method, 'path': path})
                            route.abort()
                        else:
                            route.continue_()

                    context.route('**/*', guard)
                    context.route_web_socket('**/*', lambda ws: ws.close())
                    page.on('request', lambda r: requests.append({
                        'method': r.method,
                        'path': r.url.removeprefix(server.origin).split('?', 1)[0],
                    }))
                    page.on('pageerror', lambda e: errors.append(str(e)))

                    def capture(name):
                        assert page.url.startswith(server.origin + '/')
                        assert page.locator('input[type=password]').evaluate_all(
                            '(es)=>es.every(e=>e.value === "")'
                        )
                        page.evaluate('''() => {
                            let label = document.getElementById('qa-label');
                            if (!label) {
                                label = document.createElement('div'); label.id = 'qa-label';
                                label.style = 'position:fixed;top:0;left:0;z-index:2147483647;background:#f4d284;color:#101010;padding:4px 8px;font:12px monospace;pointer-events:none';
                                document.body.append(label);
                            }
                            label.textContent = 'LOCAL QA · SYNTHETIC PUBLIC DATA · NO ORDERS';
                        }''')
                        page.screenshot(path=str(out / name))

                    def pointer_option(select, value):
                        # No select_option or synthetic dispatch: hit-test a visible listbox row.
                        assert select.evaluate('(e)=>e.size > 1')
                        option = select.locator(f'option[value="{value}"]')
                        expect(option).to_be_enabled()
                        option.scroll_into_view_if_needed()
                        box = option.bounding_box()
                        assert box and box['width'] > 0 and box['height'] > 0
                        x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
                        assert select.evaluate('''(e, p) => {
                            const hit = document.elementFromPoint(p.x, p.y);
                            return hit === e || e.contains(hit);
                        }''', {'x': x, 'y': y})
                        page.mouse.click(x, y)

                    def assert_open():
                        expect(page.locator('#strategy-modal')).to_be_visible()
                        assert page.locator('#strategy-modal').evaluate('(e)=>e.open')
                        expect(page.locator('#config')).to_be_visible()
                        expect(page.locator('#save-config')).to_be_disabled()

                    def collapsed(select, value, search, query):
                        expect(select).to_have_value(value)
                        expect(select).to_have_js_property('size', 0)
                        expect(search).to_have_value(query)
                        assert_open()

                    page.goto(server.origin)
                    page.locator('#login [name=password]').fill('synthetic-owner-password')
                    page.locator('#login button').click()
                    expect(page.locator('#workspace')).to_be_visible()
                    page.locator('#new-strategy').click()
                    first, other = (page.locator(f'#pair-select-{n}') for n in range(2))
                    search, second_search = (page.locator(f'#market-search-{n}') for n in range(2))
                    expect(first.locator('option[value=ETH]')).to_be_enabled()
                    expect(other.locator('option[value=DOGE]')).to_be_enabled()
                    page.evaluate('''() => {
                        window.qaPairChanges = [0, 0];
                        for (let n=0; n<2; n++) document.getElementById('pair-select-'+n)
                            .addEventListener('change', ()=>window.qaPairChanges[n]++);
                    }''')
                    second_search.fill('dOgE')
                    pointer_option(other, 'DOGE')
                    collapsed(other, 'DOGE', second_search, 'dOgE')
                    checks.append('other leg pointer selection collapses and preserves mixed-case query')

                    search.fill('xRp')
                    expect(first).to_have_value('')
                    expect(first).to_have_js_property('size', 2)
                    capture('synthetic-pointer-before.png')
                    pointer_option(first, 'XRP')
                    collapsed(first, 'XRP', search, 'xRp')
                    expect(other).to_have_value('DOGE')
                    assert page.evaluate('window.qaPairChanges') == [1, 1]
                    capture('synthetic-pointer-after.png')
                    checks.append('real pointer selects XRP; native list collapses, query and open form retained')

                    # Explicit Search reopens while retaining exactly the current selection.
                    page.locator('#market-search-button-0').click()
                    expect(first).to_have_js_property('size', 2)
                    expect(first).to_have_value('XRP')
                    pointer_option(first, 'XRP')
                    collapsed(first, 'XRP', search, 'xRp')
                    assert page.evaluate('window.qaPairChanges') == [1, 1]
                    checks.append('same-current-option pointer click collapses after reopen without another change')

                    search.fill('eTh')
                    expect(first).to_have_value('')
                    expect(first).to_have_js_property('size', 2)
                    first.focus()
                    first.press('ArrowDown')
                    collapsed(first, 'ETH', search, 'eTh')
                    expect(other).to_have_value('DOGE')
                    expect(other).to_have_js_property('size', 0)
                    expect(second_search).to_have_value('dOgE')
                    assert page.evaluate('window.qaPairChanges') == [2, 1]
                    checks.append('keyboard change collapses independently; other leg and form remain intact')

                    search.fill('no-such-pair')
                    expect(first).to_have_value('')
                    expect(first).to_have_js_property('size', 2)
                    pointer_option(first, '')
                    expect(first).to_have_js_property('size', 2)
                    assert_open()
                    checks.append('empty placeholder click does not collapse or select an instrument')
                    search.fill('eTh')
                    first.focus()
                    first.press('ArrowDown')
                    collapsed(first, 'ETH', search, 'eTh')
                    capture('synthetic-keyboard-after.png')
                    assert not errors, errors
                    assert not blocked, blocked
                    assert all(r['method'] == 'GET' or r['path'] == '/api/auth/login' for r in requests)
                    assert not any(r['path'] in (
                        '/api/live/configure', '/api/live/prepare', '/api/live/setup',
                        '/api/live/check', '/api/live/start', '/api/live/launch',
                    ) for r in requests)
                    checks.append('no configure/setup/check/start/order requests or browser page errors')
                finally:
                    browser.close()
            passed = True
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            (out / 'results.json').write_text(json.dumps({
                'passed': passed, 'checks': checks, 'page_errors': errors,
                'requests': requests, 'blocked': blocked,
                'server_thread_stopped': not thread.is_alive(),
                'mode': 'SYNTHETIC_LOCAL_READ_ONLY_NO_ORDERS',
            }, ensure_ascii=False, indent=2))
            assert not thread.is_alive(), 'loopback server failed to stop'
    print(json.dumps({'passed': len(checks), 'checks': checks}, ensure_ascii=False))


if __name__ == '__main__':
    main()
