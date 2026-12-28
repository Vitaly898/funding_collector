"""Authenticated portfolio view with local fixtures; no exchange credentials."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from funding_collector.live import Identity
from funding_collector.live_web import make_server
from funding_collector.portfolio import EVEDEX
from funding_collector.web_auth import initialize_owner


def main():
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        root = Path(folder).resolve()
        initialize_owner(root, 'synthetic-owner-password')
        server = make_server(root, port=0)
        tracker = server.portfolio
        account = Identity(EVEDEX, 'local-account', '0x' + '1' * 40)
        with tracker.lock:
            tracker.accounts = lambda _: [account]
            tracker.private = lambda _: dict(equity='48', positions=[
                dict(symbol='TESTUSD', quantity='-3', pnl='-2', volume='24')])
            tracker.read = lambda url: []
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
            page = browser.new_page()
            page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(server.origin+'/') else r.abort())
            page.route_web_socket('**/*', lambda ws: ws.close())
            page.goto(server.origin)
            page.locator('#login [name=password]').fill('synthetic-owner-password')
            page.locator('#login button').click()
            page.locator('#tab-portfolio').click()
            row = page.locator('#portfolio-positions tr')
            expect(page.locator('#portfolio-total')).to_contain_text('48,00 USDT')
            expect(row).to_have_count(1)
            expect(row).to_contain_text('TESTUSD')
            expect(row).to_contain_text('Шорт · 3')

            def unavailable(_):
                raise OSError('synthetic outage')

            with tracker.lock:
                tracker.private = unavailable
                tracker.expires = 0
            page.locator('#portfolio-days').select_option('7')
            expect(row).to_contain_text('Устарело')
            expect(page.locator('#portfolio-total')).to_have_text('—')
            expect(page.locator('#portfolio-status')).to_contain_text('Неполный баланс')
            browser.close()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == '__main__':
    main()
