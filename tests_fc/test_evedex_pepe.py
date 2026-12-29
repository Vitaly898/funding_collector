"""Dollar-sized EVEDEX / Lighter RH entry, using exchange-shaped offline fixtures."""
from dataclasses import asdict
from decimal import Decimal
import json
import sqlite3
import time

import pytest

from funding_collector import supervised
from funding_collector.domain import Reject
from funding_collector.evedex import EvedexLivePublic, LIVE, live_market
from funding_collector.execution_failure import VenueReadError
from funding_collector.keystore import _binding
from funding_collector.lighter import LighterPublicAdapter
from funding_collector.live_markets import MarketDirectory
from funding_collector.live_web_service import LiveService
from funding_collector.signer_factory import evedex_snapshot, sdk_factory
from funding_collector.signer_session import ACK, SignerSession
from tests_fc.stepwise_sdk_probe import factory as lighter_factory
from tests_fc.test_evedex import market
from tests_fc.test_supervised import PASSWORD

RH = 'lighter-rh-mainnet'
OWNER = '0x' + '22' * 20


def pepe():
    return dict(market(), id='pepe-usd', name='1000PEPEUSD',
                **{'from': dict(id='pepe', symbol='PEPE', avgLastPrice=.000004)},
                lotSize=1000, priceIncrement='.000001', quantityIncrement=100,
                minQuantity=100, maxQuantity=1477664800, minVolume=100,
                minPrice='.000756', maxPrice='.00756', maxLeverage=20)


@pytest.mark.parametrize('change', [
    dict(lotSize=1), dict(multiplier=1000), dict(id='1000pepe-usd'), dict(name='PEPEUSD'),
    {'from': dict(id='pepe', symbol='1000PEPE')}, {'from': dict(id='1000pepe', symbol='PEPE')},
])
def test_refuse_mismatched_pack(change):
    with pytest.raises(Reject):
        live_market(dict(pepe(), **change))


def public(root, dep):
    if dep == LIVE:
        adapter = EvedexLivePublic(root)
        adapter.catalog = lambda: dict(markets=[pepe()], observed_at_unix_s=time.time())

        def depth(route, **params):
            assert route == 'market/1000PEPEUSD/deep'
            now = time.time()
            return dict(t=int(now*1000), bids=[dict(price='.003999', quantity=1000000)],
                        asks=[dict(price='.004001', quantity=1000000)]), now, now

        adapter.client.get_with_receipt = depth
        return adapter
    assert dep == RH
    adapter = LighterPublicAdapter('rh', root)

    def get(route, **params):
        if route == 'orderBookDetails':
            return dict(code=200, order_book_details=[dict(
                symbol='1000PEPE', market_id=4120, market_type='perp', status='active',
                supported_size_decimals=0, supported_price_decimals=6,
                min_base_amount='1500', min_quote_amount='10')]), time.time()
        assert route == 'orderBookOrders' and params['market_id'] == 4120
        return dict(code=200, bids=[dict(price='.003999', remaining_base_amount='1000000')],
                    asks=[dict(price='.004001', remaining_base_amount='1000000')]), time.time()

    adapter.client.get = get
    return adapter


def reader(spec):
    source = public(spec.artifacts, spec.identity.deployment)
    if spec.identity.deployment == LIVE:
        return evedex_snapshot(source, spec)
    return source.snapshot(spec.symbol)


def pair_factory(spec, secret):
    if spec.identity.deployment == RH:
        adapter, snapshot = lighter_factory(spec, secret, public_source=public)
    else:
        adapter, snapshot = sdk_factory(spec, secret, public_factory=lambda *args: public(spec.artifacts, LIVE))
        orders = {}
        position = 0
        fail_once = True

        def exchange(method, path, body=None):
            nonlocal position, fail_once
            if path == 'user/me':
                return dict(id=spec.identity.account, wallet=OWNER, exchangeId=42, disabledPFTrading=False)
            if path == 'user/oct/delegate':
                return dict(list=[dict(delegate=spec.identity.signer)])
            if path == 'order/opened':
                return []
            if path == 'position':
                return [dict(user='42', instrument='1000PEPEUSD', side='BUY', quantity=position)]
            if method == 'POST':
                assert path == 'v2/order/limit' and body['instrument'] == '1000PEPEUSD'
                assert body['timeInForce'] == 'GTC' and 'postOnly' not in body
                assert body['id'] not in orders and body['side'] == 'BUY'
                size = int(body['quantity'])
                filled = 50000 if not orders else size
                position += filled
                row = dict(body, user='42', type='LIMIT', unFilledQuantity=str(size-filled),
                           status='CANCELLED' if size != filled else 'FILLED')
                orders[body['id']] = row
                return row
            _, ident, *tail = path.split('/')
            if fail_once:
                fail_once = False
                raise VenueReadError('read_timeout')
            row = orders[ident]
            if not tail:
                return row
            assert tail == ['fill']
            return [dict(id=ident, fillQuantity=int(row['quantity'])-int(row['unFilledQuantity']),
                         fillPrice=row['limitPrice'], fee=[], createdAt='2026-12-01T10:00:00Z')]

        adapter._request = exchange
    supervised.public_snapshot = reader
    return adapter, snapshot


def test_usd_step_to_partial_fill_and_rh_hedge(tmp_path):
    directory = MarketDirectory(tmp_path/'public', factory=public)
    quote = directory.quote(LIVE, RH, '1000PEPE', preview_notional='400.39', order_notional='400.39')
    assert [leg['public_symbol'] for leg in quote['legs']] == ['1000PEPEUSD', '1000PEPE']
    assert [leg['symbol'] for leg in quote['legs']] == ['1000PEPE', '1000PEPE']
    sizing = quote['sizing']
    assert sizing['status'] == 'ready' and Decimal(sizing['actual_order_usd']) == 400
    assert sizing['quantity'] == sizing['order_quantity'] == '100000'
    assert directory.quote(LIVE, RH, '1000PEPE', preview_notional='400', order_notional='50')[
        'sizing']['status'] == 'order_below_minimum'
    creds = dict(owner=OWNER, api_key='dummy-api', oct_private_key='11'*32)
    identities = [_binding(LIVE, 'user', None, json.dumps(creds)), _binding(RH, '123', 4, '05'*40)]
    legs = [dict(identity=asdict(identity), symbol=leg['symbol'], asset_id=str(leg['asset_id']),
                 max_quantity=sizing['quantity'], max_notional='410', max_slippage_bps='100')
            for identity, leg in zip(identities, quote['legs'])]
    config = dict(version=2, legs=legs, lifetime=90, poll_seconds=.1,
                  intent=dict(id='pepe-entry', quantity=sizing['quantity'], side='buy', stepwise=dict(
                      mode='DN_PRIVATE_INDEPENDENT_V1', total_target=sizing['quantity'],
                      per_order_step=sizing['order_quantity'], maker_timeout_seconds=60,
                      entry_target_bps='-50', wait_until_stopped=True)))
    service = LiveService(tmp_path/'private', public_reader=reader,
                          session_factory=lambda v,s: SignerSession(v,s,factory=pair_factory))
    try:
        service.configure(config)
        for i, key in enumerate([creds, '05'*40]):
            service.setup(i, key, PASSWORD)
        service.start([PASSWORD]*2, ACK)
        deadline = time.monotonic()+25
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        state = service.status()['state']
        assert state['status'] == 'COMPLETED_CONFIRMED', state
        assert Decimal(state['primary_filled']) == Decimal(state['hedge_filled']) == 100000
        for i, sizes in enumerate([[100000, 50000], [50000, 50000]]):
            with sqlite3.connect(service.root/f'signer-{i}'/'orders.sqlite3') as db:
                assert [Decimal(json.loads(row)['quantity']) for row, in db.execute(
                    'select request from orders order by rowid')] == sizes
    finally:
        service.close()
