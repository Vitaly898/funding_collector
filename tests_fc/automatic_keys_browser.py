"""Synthetic status/migration fixtures over actual localhost assets/auth. NO REAL TRADING."""
import json
from playwright.sync_api import expect
from tests_fc import connections_list_browser as harness


def run(page, out, server, root):
    ready = [True, True]
    configured = [True, True]
    calls = []
    connections = [dict(deployment=d, account=str(100+n), signer='synthetic-hidden', api_key_index=3) for n,d in enumerate(('lighter-core-mainnet','lighter-rh-mainnet'))]
    def status(route):
        data = route.fetch().json()
        data.update(connections=connections, vaults=[dict(configured=c,automatic_ready=v) for c,v in zip(configured,ready)])
        route.fulfill(json=data)
    def migration(route):
        calls.append(route.request.post_data_json)
        if len(calls)==1:
            route.fulfill(status=409,json={'error':'runtime_locked'})
        else:
            ready[:]=[True,True]
            data=server.service.status()
            data.update(connections=connections,vaults=[dict(configured=True,automatic_ready=True) for _ in ready])
            route.fulfill(json=data)
    page.route('**/api/live/status',status)
    page.route('**/api/live/unlock-runtime',migration)
    page.reload()
    expect(page.locator('#workspace')).to_be_visible()
    page.locator('#tab-connections').click()
    expect(page.locator('#connection-list .connection-card')).to_have_count(2)
    expect(page.locator('#connection-list')).to_contain_text('Готово к запуску')
    expect(page.locator('#migrate-connections')).to_be_hidden()
    expect(page.locator('#runtime-unlock')).to_be_hidden()
    assert page.locator('#connection-migration-modal #runtime-unlock').count()==1
    assert 'synthetic-hidden' not in page.locator('#connection-list').inner_text()
    def shot(name):
        page.locator('.badge').evaluate("e=>e.textContent='SYNTHETIC LOCALHOST · NO REAL TRADING'")
        assert not any(page.locator('input[type=password]').evaluate_all('(es)=>es.map(e=>e.value)'))
        page.screenshot(path=str(out/'screens'/name),full_page=True)
    shot('automatic-list-desktop.png')
    page.set_viewport_size(dict(width=390,height=844))
    shot('automatic-list-mobile.png')
    page.set_viewport_size(dict(width=1440,height=1000))
    configured[:]=[False,False]; ready[:]=[False,False]
    page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click()
    expect(page.locator('#connection-list .connection-card')).to_have_count(0)
    expect(page.locator('#create-connection')).to_be_enabled()
    configured[:]=[True,True]
    ready[:]=[False,False]
    page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click()
    expect(page.locator('#migrate-connections')).to_be_visible()
    expect(page.locator('#connection-migration-modal')).to_be_hidden()
    page.locator('#migrate-connections').click()
    page.locator('[name=primary_passphrase]').fill('synthetic-old-password')
    page.locator('#cancel-migration').click()
    expect(page.locator('[name=primary_passphrase]')).to_have_value('')
    assert not calls
    for attempt in range(2):
        if attempt==0: page.locator('#migrate-connections').click()
        for field in ('primary_passphrase','hedge_passphrase'):
            page.locator(f'[name={field}]').fill('synthetic-old-password')
        page.locator('#runtime-unlock button[type=submit]').click()
        if attempt==0:
            expect(page.locator('#runtime-status')).to_contain_text('Не удалось')
            expect(page.locator('#connection-migration-modal')).to_be_visible()
            expect(page.locator('[name=primary_passphrase]')).to_have_value('')
        else:
            expect(page.locator('#connection-migration-modal')).to_be_hidden()
            expect(page.locator('#migrate-connections')).to_be_hidden()
    assert len(calls)==2
    page.unroute('**/api/live/status',status)
    page.reload();expect(page.locator('#workspace')).to_be_visible();page.locator('#tab-connections').click();page.locator('#create-connection').click()
    shot('automatic-empty-create-desktop.png')
    return ['SYNTHETIC readiness: two Core/RH cards; no normal unlock; desktop/mobile', 'SYNTHETIC legacy explicit-only migration: cancel clears, failure inline, success closes and removes entry', 'actual HTTP assets/auth; empty native creation modal']

harness.run=run
if __name__=='__main__':harness.main()
