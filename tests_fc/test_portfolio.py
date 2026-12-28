import asyncio
from decimal import Decimal
import threading
from types import SimpleNamespace

from funding_collector.account_history import ENTROPY, NATIVE
from funding_collector.live import Identity
from funding_collector.live_evedex import EvedexAccount
from funding_collector.portfolio import EVEDEX, Portfolio, evedex_observation


def test_shared_equity_fx_positions_and_history_gaps(tmp_path):
    user = '0x' + '1' * 40
    accounts = [Identity(d, user, '0x' + digit * 40) for d, digit in [(NATIVE, '2'), (ENTROPY, '3')]]
    failed = set()

    def read(url, data=None):
        if data is None:
            return dict(error=[], result=dict(USDCUSD=dict(c=['0.99']), USDTZUSD=dict(c=['0.90'])))
        if data['type'] == 'userAbstraction':
            return 'unifiedAccount'
        if data['type'] == 'spotClearinghouseState':
            return dict(balances=[dict(coin='USDC', total='100')])
        symbol = 'io:XYZ' if data['dex'] else 'XYZ'
        if symbol in failed:
            raise OSError()
        if data['type'] == 'metaAndAssetCtxs':
            return dict(universe=[dict(name=symbol)]), [dict(markPx='9.5')]
        return dict(assetPositions=[dict(position=dict(coin=symbol, szi='-2', positionValue='19',
                                                      unrealizedPnl='1', liquidationPx=None))])

    tracker = Portfolio(tmp_path, lambda _: accounts, None, read)
    first = tracker.overview(1)
    assert first['complete'] and Decimal(first['total']) == 110
    assert [r['symbol'] for r in first['positions']] == ['io:XYZ', 'XYZ']
    assert all(r['side'] == 'short' and r['size_usd'] == '19' and r['price'] == '9.5' for r in first['positions'])
    failed.add('io:XYZ')
    tracker.expires = 0
    second = tracker.overview(7)
    assert not second['complete'] and second['positions'][0]['stale']
    tracker._record(second)
    assert tracker.overview(30)['history'][-1][-1] is None
    accounts.pop()
    assert tracker.overview(1)['complete']
    assert len(tracker.overview(1)['positions']) == 1


def test_lighter_separate_origins_nulls_and_account_mismatch(tmp_path):
    accounts = [Identity(d, '123', 'signer', 4) for d in ('lighter-core-mainnet', 'lighter-rh-mainnet')]

    def read(url):
        if 'kraken' in url:
            raise OSError()
        if url.endswith('orderBookDetails'):
            return dict(code=200, order_book_details=[dict(market_id=3, symbol='BTC', mark_price='100')])
        return dict(code=200, accounts=[dict(account_index=456 if 'api.rh' in url else 123,
                    total_asset_value='80', collateral='75', positions=[dict(symbol='BTC', market_id=3,
                    position='2', sign=-1, position_value='200', liquidation_price='0', unrealized_pnl='0')])])

    snapshot = Portfolio(tmp_path, lambda _: accounts, None, read).overview(1)
    assert snapshot['total'] is None and not snapshot['complete']
    assert len(snapshot['positions']) == 1
    assert snapshot['positions'][0]['price'] == '100'
    assert snapshot['positions'][0]['liquidation'] is None
    assert snapshot['accounts'][1]['at'] is None


def test_sampler_records_without_a_browser_and_another_instance_can_read_it(tmp_path):
    account = Identity('lighter-core-mainnet', '7', 'signer', 4)
    def read(url):
        return dict(code=200, accounts=[dict(account_index=7, positions=[], total_asset_value='0')])
    recorded = threading.Event()
    class ObservedPortfolio(Portfolio):
        def _record(self, snapshot):
            super()._record(snapshot)
            recorded.set()
    sampler = ObservedPortfolio(tmp_path, lambda _: [account], None, read)
    sampler.worker.start()
    try:
        assert recorded.wait(5)
    finally:
        sampler.stop.set()
        sampler.worker.join()
    current = Portfolio(tmp_path, lambda _: [account], None, read).overview(1)
    assert current['complete'] and current['history'][0][-1] == '0'


def test_evedex_reads_only_account_fields_and_uses_funding_plus_open_pnl():
    reader = EvedexAccount()
    reader.identity = SimpleNamespace(account='u1')
    reader.owner = 'owner'
    reader.authority = SimpleNamespace(require_read=lambda identity: None)
    def request(method, path):
        assert method == 'GET'
        return {'user/me': dict(id='u1', wallet='owner'),
                'position': dict(list=[dict(user='u1', instrument='NEWUSD', quantity='3',
                                            side='SELL', bankruptcyPrice=30, unRealizedPnL='-2'),
                                       dict(user='u1', instrument='BTCUSD', quantity=0, side='BUY', unRealizedPnL=0)]),
                'market/available-balance': dict(availableBalance=3, funding=dict(balance=50, currency='usdt'),
                                                  position=[dict(instrument='NEWUSD', side='SELL', volume='24')])}[path]
    reader._request = request
    result = asyncio.run(reader.portfolio())
    positions, _, balances = evedex_observation(SimpleNamespace(deployment=EVEDEX, account='u1'), lambda _: result,
        lambda url: [dict(name='NEWUSD', to=dict(symbol='USD'), lotSize=1, multiplier=1, markPrice=8)])
    assert balances == [('USDT', Decimal(48))]
    assert len(positions) == 1
    assert positions[0]['quantity'] == '3'
    assert positions[0]['side'] == 'short' and positions[0]['size_usd'] == '24'
    assert positions[0]['liquidation'] is None
