"""Both isolated signers execute PEPE in contract units; only HTTP is simulated."""
from dataclasses import asdict
from decimal import Decimal
import asyncio
import hashlib
import hmac
import json
import sqlite3
import time
from urllib.parse import parse_qsl, urlsplit

import pytest

from funding_collector import live_usdt_perps, supervised
from funding_collector.domain import Reject
from funding_collector.keystore import _binding
from funding_collector.live import Authority, Order
from funding_collector.live_markets import MarketDirectory
from funding_collector.live_web_service import LiveService
from funding_collector.signer_factory import futures_snapshot, sdk_factory
from funding_collector.signer_session import ACK, SignerSession
from funding_collector.usdt_perps import BINANCE, BYBIT, ORIGINS, Perpetual, PublicPerps
from tests_fc.test_supervised import PASSWORD

SYMBOL = '1000PEPEUSDT'
ACCOUNTS = {BINANCE: 'alias123', BYBIT: '12345'}


def key(venue):
    return dict(api_key='test-key-'+venue, api_secret='test-secret-'+venue)


def metadata(venue):
    if venue == BINANCE:
        return dict(symbol=SYMBOL, pair=SYMBOL, baseAsset='1000PEPE', quoteAsset='USDT', marginAsset='USDT',
                    contractType='PERPETUAL', status='TRADING', orderTypes=['LIMIT'], timeInForce=['GTX','IOC'],
                    filters=[dict(filterType='LOT_SIZE', minQty='1', maxQty='100000000', stepSize='1'),
                             dict(filterType='MIN_NOTIONAL', notional='5'),
                             dict(filterType='PRICE_FILTER', minPrice='.000001', maxPrice='1', tickSize='.000001')])
    return dict(symbol=SYMBOL, baseCoin='1000PEPE', quoteCoin='USDT', settleCoin='USDT', status='Trading',
                contractType='LinearPerpetual', leverageFilter={'maxLeverage':'25'},
                lotSizeFilter=dict(minOrderQty='100', maxOrderQty='100000000', qtyStep='100', minNotionalValue='5'),
                priceFilter=dict(minPrice='.000001', maxPrice='1', tickSize='.000001'))


def public(venue, path):
    adapter = PublicPerps(venue, path)
    bid, ask = [['0.003999','1000000']], [['0.004001','1000000']]

    def get(route, **params):
        assert adapter.valid_route(route, params)
        now = time.time()
        if route.endswith('exchangeInfo'):
            return dict(symbols=[metadata(venue)]), now
        if route.endswith('instruments-info'):
            return dict(retCode=0, result=dict(category='linear', nextPageCursor='', list=[metadata(venue)])), now
        if route.endswith('depth'):
            return dict(T=int(now*1000), bids=bid, asks=ask), now
        return dict(result=dict(s=SYMBOL, b=bid, a=ask, ts=int(now*1000))), now

    adapter.get = get
    return adapter


def reader(spec):
    return futures_snapshot(public(spec.identity.deployment, spec.artifacts), spec)


class Exchange:
    def __init__(self, venue, *, lost_ack=False):
        self.venue = venue
        self.orders = {}
        self.lost_ack = lost_ack
        self.leverage = 3
        self.carried = Decimal(0)

    def __call__(self, request):
        url = urlsplit(request.full_url)
        assert ORIGINS[self.venue] == 'https://'+url.netloc
        payload = request.data.decode() if request.data else url.query
        headers = {k.lower():v for k,v in request.header_items()}
        secret = key(self.venue)
        if self.venue == BINANCE:
            data, sig = payload.rsplit('&signature=', 1)
            assert headers['x-mbx-apikey'] == secret['api_key']
            assert sig == hmac.new(secret['api_secret'].encode(),data.encode(),hashlib.sha256).hexdigest()
            return self.binance(request.method, url.path, dict(parse_qsl(data)))
        signed = headers['x-bapi-timestamp']+secret['api_key']+'5000'+payload
        assert headers['x-bapi-api-key'] == secret['api_key']
        assert headers['x-bapi-sign'] == hmac.new(secret['api_secret'].encode(),signed.encode(),hashlib.sha256).hexdigest()
        params = json.loads(payload) if request.method == 'POST' else dict(parse_qsl(payload))
        return dict(retCode=0, result=self.bybit(url.path, params))

    def position(self):
        return self.carried + sum(Decimal(o['filled'])*(1 if o['side'].lower() == 'buy' else -1)
                                  for o in self.orders.values())

    def accepted(self, row, client, qty):
        assert client not in self.orders
        primary = row['timeInForce'] in ('GTX', 'PostOnly')
        if row['reduceOnly']:
            pos = self.position()
            assert abs(pos) >= Decimal(qty) and (pos > 0) == (row['side'].lower() == 'sell')
        filled = Decimal(qty)/2 if not self.orders and primary else Decimal(qty)
        row['filled'] = str(filled)
        self.orders[client] = row
        if self.lost_ack:
            self.lost_ack = False
            raise TimeoutError()
        return row

    def binance(self, method, route, p):
        assert p.get('symbol', SYMBOL) == SYMBOL
        if route.endswith('balance'):
            return [dict(asset='USDT', accountAlias=ACCOUNTS[BINANCE])]
        if route.endswith('accountConfig'):
            return dict(canTrade=True, dualSidePosition=False)
        if route.endswith('symbolConfig'):
            return [dict(symbol=SYMBOL, marginType='CROSSED', leverage=self.leverage)]
        if route.endswith('leverageBracket'):
            return [dict(symbol=SYMBOL, brackets=[dict(initialLeverage=25)])]
        if route.endswith('leverage'):
            self.leverage = int(p['leverage'])
            return dict(symbol=SYMBOL, leverage=self.leverage)
        if route.endswith('positionRisk'):
            return [dict(symbol=SYMBOL, positionSide='BOTH', positionAmt=str(self.position()))]
        if route.endswith('openOrders'):
            return []
        if route.endswith('order'):
            if method == 'POST':
                assert p['type'] == 'LIMIT' and p['positionSide'] == 'BOTH'
                client = p['newClientOrderId']
                row = dict(p, clientOrderId=client, orderId=len(self.orders)+1, origQty=p['quantity'],
                           reduceOnly=p['reduceOnly']=='true')
                return self.accepted(row, client, p['quantity'])
            row = self.orders[p['origClientOrderId']]
            return dict(row, executedQty=row['filled'], status='FILLED' if row['filled']==row['origQty'] else 'CANCELED')
        assert route.endswith('userTrades')
        row, = (r for r in self.orders.values() if str(r['orderId']) == p['orderId'])
        return [dict(row, id=row['orderId'], qty=row['filled'], commission='.02', commissionAsset='USDT', time=1750000000000)]

    def bybit(self, route, p):
        assert p.get('symbol', SYMBOL) == SYMBOL
        if route.endswith('query-api'):
            return dict(userID=12345, apiKey=key(BYBIT)['api_key'], readOnly=0, permissions={'ContractTrade':['Order']})
        if route.endswith('account/info'):
            return dict(marginMode='REGULAR_MARGIN')
        if route.endswith('set-leverage'):
            self.leverage = int(p['buyLeverage'])
            return {}
        assert p['category'] == 'linear'
        if route.endswith('position/list'):
            qty = self.position()
            rows = [dict(symbol=SYMBOL, positionIdx=0, leverage=str(self.leverage), size=str(abs(qty)),
                         side='Buy' if qty>0 else 'Sell')] if qty or 'symbol' in p else []
        elif route.endswith('order/create'):
            assert p['orderType'] == 'Limit' and p['positionIdx'] == 0
            client = p['orderLinkId']
            return self.accepted(dict(p,orderId=f'uuid-{len(self.orders)+1}'), client, p['qty'])
        elif route.endswith('order/realtime'):
            rows = []
        elif route.endswith('order/history'):
            row = self.orders[p['orderLinkId']]
            rows = [dict(row, cumExecQty=row['filled'], orderStatus='Filled' if row['filled']==row['qty'] else 'Cancelled')]
        else:
            assert route.endswith('execution/list')
            row, = (r for r in self.orders.values() if r['orderId']==p['orderId'])
            rows = [dict(row, execType='Trade', execId=row['orderId'], execQty=row['filled'], execPrice=row['price'],
                         execFee='.02', feeCurrency='USDT', execTime='1750000000000')]
        return dict(category='linear', list=rows, nextPageCursor='')


def factory(spec, secret):
    venue = spec.identity.deployment
    exchange = Exchange(venue)
    if 'exit_spread' in spec.stepwise:
        sign = 1 if spec.stepwise['role'] == 'primary' else -1
        exchange.carried = sign*Decimal('50000')
    live_usdt_perps._http = exchange
    supervised.public_snapshot = reader
    return sdk_factory(spec, secret, public_factory=public)


@pytest.mark.parametrize('primary,hedge', [(BINANCE,BYBIT),(BYBIT,BINANCE)])
def test_two_futures_signers(tmp_path, primary, hedge):
    directory = MarketDirectory(tmp_path, factory=lambda root,dep:public(dep,root))
    quote = directory.quote(primary, hedge, '1000PEPE', preview_notional='200', order_notional='200')
    total = quote['sizing']['quantity']
    assert total == '50000' and quote['sizing']['status'] == 'ready'
    legs = []
    for venue, market in zip([primary,hedge], quote['legs']):
        identity = _binding(venue, ACCOUNTS[venue], None, json.dumps(key(venue)))
        legs.append(dict(identity=asdict(identity), symbol=market['symbol'], asset_id=market['asset_id'],
                         max_quantity=total, max_notional='210', max_slippage_bps='100'))
    config = dict(version=2, legs=legs, lifetime=90, poll_seconds=.1,
                  intent=dict(id='cex-entry', quantity=total, side='buy', stepwise=dict(
                      mode='DN_PRIVATE_INDEPENDENT_V1', total_target=total, per_order_step=total,
                      maker_timeout_seconds=60, entry_target_bps='-50', wait_until_stopped=True, leverage=5)))
    service = LiveService(tmp_path/'private', public_reader=reader,
                          session_factory=lambda v,s:SignerSession(v,s,factory=factory))
    try:
        for venue in (primary,hedge):
            service.prepare(None, venue, ACCOUNTS[venue], None, key(venue), PASSWORD)
        service.configure(config)
        service.start([PASSWORD]*2, ACK)
        deadline = time.monotonic()+25
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        state = service.status()['state']
        assert state['status'] == 'COMPLETED_CONFIRMED', state
        assert Decimal(state['primary_filled']) == Decimal(state['hedge_filled']) == 50000
        for i,sizes in enumerate([[50000,25000],[25000,25000]]):
            with sqlite3.connect(service.root/f'signer-{i}'/'orders.sqlite3') as db:
                assert [Decimal(json.loads(r)['quantity']) for r, in db.execute(
                    'select request from orders order by rowid')] == sizes
        service.launch_exit('cex-entry', confirmed=True, target_spread_bps='50',
                            authority_id='a'*64, epoch=service._epoch)
        deadline = time.monotonic()+25
        while service.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        exit_state = service.status()['state']['exit']
        assert exit_state['status'] == 'COMPLETED_CONFIRMED', exit_state
        assert Decimal(exit_state['primary_filled']) == Decimal(exit_state['hedge_filled']) == 50000
    finally:
        service.close()


@pytest.mark.parametrize('venue,change', [(BYBIT,dict(settleCoin='USDC')), (BYBIT,dict(contractType='InversePerpetual')),
                                         (BINANCE,dict(contractType='CURRENT_QUARTER')), (BINANCE,dict(baseAsset='PEPE'))])
def test_reject_other_contract_units(venue, change):
    with pytest.raises(Reject):
        Perpetual(venue, dict(metadata(venue), **change))


@pytest.mark.parametrize('venue', [BINANCE, BYBIT])
def test_lost_ack_reopens_same_order_after_restart(tmp_path, monkeypatch, venue):
    encoded = json.dumps(key(venue))
    identity = _binding(venue, ACCOUNTS[venue], None, encoded)
    market = Perpetual(venue, metadata(venue))
    market.symbol = market.base_asset
    grant = Authority(identity, market.symbol, market.market_id, '50000', '210', '50')
    adapter = live_usdt_perps.BinancePrivate if venue == BINANCE else live_usdt_perps.BybitPrivate
    exchange = Exchange(venue, lost_ack=True)
    monkeypatch.setattr(live_usdt_perps, '_http', exchange)
    order = Order('0x'+'a'*32, 'buy', '50000', '.004', '.004', 'LIMIT')
    grant.arm(ACK, lifetime=60)
    for attempt in range(2):
        private = adapter(identity, encoded, market, grant, tmp_path)
        try:
            if attempt == 0:
                assert asyncio.run(private.submit(order)) == dict(status='UNKNOWN', filled_base=None)
            else:
                with pytest.raises(Reject):
                    asyncio.run(private.submit(order))
                status = asyncio.run(private.order_status(order.client_id))
                assert status['filled_base'] == '25000'
                with pytest.raises(Reject):
                    asyncio.run(private.fills('foreign'))
                assert asyncio.run(private.fills(status['order_id']))[0]['quantity'] == '25000'
                assert len(exchange.orders) == 1
        finally:
            private.close()
