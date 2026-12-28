"""Shared interactions with the production combobox in Playwright acceptance runs."""
import json


def market_option(page, leg, symbol):
    return page.locator(f'#market-list-{leg} [role="option"][data-symbol={json.dumps(symbol)}]')


def choose_market(page, leg, symbol):
    page.locator(f'#market-search-{leg}').fill(symbol)
    market_option(page, leg, symbol).click()


def fill_manual_targets(page):
    page.locator('[name=history_entry_pct]').fill('0.2')
    page.locator('[name=history_exit_pct]').fill('0')


def read_only_catalog(page, origin, deployments):
    """Expose synthetic identities in read-only scenarios with no credential setup."""
    catalog = [dict(deployment=dep, account=f'fixture-{i}', signer=f'synthetic-key-{i}')
               for i, dep in enumerate(deployments)]

    def status(route):
        response = route.fetch()
        if response.ok:
            data = response.json()
            data['connection_catalog'] = catalog
            route.fulfill(json=data)
        else:
            route.fulfill(response=response)

    page.route(origin+'/api/live/status', status)
    page.route(origin+'/api/live/spread-history?*', lambda route: route.fulfill(json={'points': []}))
