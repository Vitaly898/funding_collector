"""Child-only, scoped HMAC API clients for Binance USD-M and Bybit linear."""
import hashlib
import hmac
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from .domain import Reject, number
from .execution_failure import VenueReadError
from .fill_fees import fee_fields
from .leverage import observation
from .live import OrderLedger
from .public import NoRedirect
from .usdt_perps import BINANCE, BYBIT, ORIGINS, Perpetual


def credentials(encoded):
    data = json.loads(encoded)
    if set(data) != {'api_key', 'api_secret'} or not all(
            isinstance(v, str) and re.fullmatch(r'[!-~]{12,256}', v) for v in data.values()):
        raise Reject('invalid_credentials')
    return data['api_key'], data['api_secret']


def _http(request):
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError()
            return json.loads(data)
    except HTTPError as error:
        with error:
            if request.method == 'GET':
                if error.code == 429:
                    raise VenueReadError('read_rate_limited') from None
                if 500 <= error.code < 600:
                    raise VenueReadError('read_server_error') from None
                if error.code == 400:
                    try:
                        not_found = json.loads(error.read(4096)).get('code') == -2013
                    except (OSError, ValueError, AttributeError):
                        not_found = False
                    if not_found:
                        raise VenueReadError('read_not_found') from None
        raise Reject('private futures request refused') from None
    except (TimeoutError, URLError, ConnectionError) as error:
        if request.method == 'GET':
            reason = getattr(error, 'reason', error)
            raise VenueReadError('read_timeout' if isinstance(reason, TimeoutError) else 'read_connection') from None
        raise Reject('private futures request unavailable') from None
    except Exception:
        # A signed URL or a venue error can contain credentials. Never forward it.
        raise Reject('private futures request unavailable') from None


class PrivatePerps:
    supports_target_exit = True
    repeatable_exact_cancel = True

    def __init__(self, identity, secret, market, authority, journal):
        authority.require_read(identity)
        self.key, self.secret = credentials(secret)
        verified = Perpetual(identity.deployment, market.raw)
        if (identity.deployment != self.venue or hashlib.sha256(self.key.encode()).hexdigest() != identity.signer
                or (market.symbol, market.market_id) != (verified.base_asset, verified.market_id)):
            raise Reject('futures execution scope mismatch')
        self.symbol = verified.symbol
        self.market, self.identity, self.authority = market, identity, authority
        self.ledger = OrderLedger(journal, identity)
        self.ledger.db.execute('CREATE TABLE IF NOT EXISTS futures_ids (oid TEXT PRIMARY KEY, client TEXT UNIQUE NOT NULL)')

    def _request(self, method, route, **params):
        self.authority.require_read(self.identity)
        if (method, route) not in self.routes or params.get('symbol', self.symbol) != self.symbol:
            raise Reject('futures endpoint outside scope')
        timestamp = str(time.time_ns()//1_000_000)
        headers = {}
        if self.venue == BINANCE:
            query = urlencode(dict(params, timestamp=timestamp, recvWindow=5000))
            signature = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
            payload = query+'&signature='+signature
            headers['X-MBX-APIKEY'] = self.key
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        else:
            payload = json.dumps(params, separators=(',', ':')) if method == 'POST' else urlencode(params)
            signed = (timestamp+self.key+'5000'+payload).encode()
            headers.update({'X-BAPI-API-KEY': self.key, 'X-BAPI-TIMESTAMP': timestamp,
                            'X-BAPI-RECV-WINDOW': '5000', 'Content-Type': 'application/json',
                            'X-BAPI-SIGN': hmac.new(self.secret.encode(), signed, hashlib.sha256).hexdigest()})
        url = ORIGINS[self.venue]+route
        if payload and method != 'POST':
            url += '?'+payload
        raw = _http(Request(url, method=method, headers=headers,
                            data=payload.encode() if method == 'POST' else None))
        if self.venue == BYBIT:
            if method == 'GET' and raw.get('retCode') == 10006:
                raise VenueReadError('read_rate_limited')
            if raw.get('retCode') != 0:
                raise Reject('Bybit private request refused')
            return raw['result']
        if isinstance(raw, dict) and 'code' in raw:
            raise Reject('Binance private request refused')
        return raw

    def _owned(self, client):
        row = self.ledger.db.execute('SELECT request FROM orders WHERE id=?', (client,)).fetchone()
        if not row:
            raise Reject('unreserved futures order')
        return json.loads(row[0])

    def _bind(self, client, oid):
        if type(oid) not in (int, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,64}', str(oid)):
            raise Reject('invalid exchange order ID')
        self.ledger.db.execute('INSERT OR IGNORE INTO futures_ids VALUES (?,?)', (str(oid), client))
        self.ledger.db.commit()
        self._verify_id(client, oid)

    def _verify_id(self, client, oid):
        if not self.ledger.db.execute('SELECT 1 FROM futures_ids WHERE oid=? AND client=?',
                                      (str(oid), client)).fetchone():
            raise Reject('foreign exchange order ID')

    async def submit(self, order):
        check = self.authority.check
        check(self.identity, self.market.symbol, self.market.market_id, order)
        self.market.validate(order.quantity, order.price)
        await self.registration()
        check(self.identity, self.market.symbol, self.market.market_id, order)
        self.ledger.reserve(order, time.time_ns()//1000, monotonic=True)
        try:
            oid = self._submit(order)
            self._bind(order.client_id, oid)
            status = 'ACK_ONLY'
        except Exception:
            status = 'UNKNOWN'
        self.ledger.status(order.client_id, status)
        return dict(status=status, filled_base=None)

    async def order_status(self, client):
        expected = self._owned(client)
        try:
            row = self._lookup(client)
        except VenueReadError as error:
            saved, = self.ledger.db.execute('SELECT status FROM orders WHERE id=?', (client,)).fetchone()
            if error.code == 'read_not_found' and saved == 'ACK_ONLY':
                raise VenueReadError('ack_lookup_pending') from None
            raise
        bybit = self.venue == BYBIT
        order_type = row['orderType'] if bybit else row['type']
        tif = ('PostOnly' if bybit else 'GTX') if expected['kind'] == 'LIMIT' else 'IOC'
        one_way = row['positionIdx'] == 0 if bybit else row['positionSide'] == 'BOTH'
        if (row['symbol'] != self.symbol or row['orderLinkId' if bybit else 'clientOrderId'] != client
                or order_type.upper() != 'LIMIT' or row['side'].lower() != expected['side']
                or row['timeInForce'] != tif or row['reduceOnly'] is not (expected['reduce_only'] == 'True')
                or not one_way
                or number(row['price']) != number(expected['price'])
                or number(row['qty' if bybit else 'origQty']) != number(expected['quantity'])):
            raise Reject('order does not match local reservation')
        status = self.statuses[row['orderStatus' if bybit else 'status']]
        filled = number(row['cumExecQty' if bybit else 'executedQty'])
        if not 0 <= filled <= number(expected['quantity']) or status == 'filled' and filled != number(expected['quantity']):
            raise Reject('invalid cumulative execution')
        oid = row['orderId']
        self._bind(client, oid)
        self.ledger.status(client, 'ACK_ONLY')
        return dict(status=status, order_id=str(oid), filled_base=str(filled))

    async def fills(self, oid):
        saved = self.ledger.db.execute('SELECT client FROM futures_ids WHERE oid=?', (str(oid),)).fetchone()
        if not saved:
            raise Reject('foreign futures executions')
        expected = self._owned(saved[0])
        seen, result = set(), []
        bybit = self.venue == BYBIT
        for row in self._trades(oid):
            trade = str(row['execId' if bybit else 'id'])
            scoped = (row['orderLinkId'] == saved[0] and row['execType'] == 'Trade') if bybit else row['positionSide'] == 'BOTH'
            if (trade in seen or row['symbol'] != self.symbol or str(row['orderId']) != str(oid)
                    or row['side'].lower() != expected['side'] or not scoped):
                raise Reject('foreign or ambiguous futures fill')
            seen.add(trade)
            fees = fee_fields(row.get('execFee' if bybit else 'commission'),
                              row.get('feeCurrency' if bybit else 'commissionAsset'), 'USDT',
                              optional=self.authority.independent)
            result.append(dict(id=trade, quantity=str(number(row['execQty' if bybit else 'qty'], True)),
                               price=str(number(row['execPrice' if bybit else 'price'], True)),
                               executed_at=str(number(row['execTime' if bybit else 'time'], True)/1000), **fees))
        if sum(number(r['quantity']) for r in result) > number(expected['quantity']):
            raise Reject('futures overfill')
        return result

    def close(self):
        self.ledger.close()
        self.key = self.secret = None


class BinancePrivate(PrivatePerps):
    venue = BINANCE
    routes = {('GET', '/fapi/v3/balance'), ('GET', '/fapi/v1/accountConfig'), ('GET', '/fapi/v1/symbolConfig'),
              ('GET', '/fapi/v1/leverageBracket'), ('POST', '/fapi/v1/leverage'), ('GET', '/fapi/v3/positionRisk'),
              ('GET', '/fapi/v1/openOrders'), ('GET', '/fapi/v1/userTrades'),
              ('GET', '/fapi/v1/order'), ('POST', '/fapi/v1/order'), ('DELETE', '/fapi/v1/order')}
    statuses = {'NEW':'open', 'PARTIALLY_FILLED':'partially_filled', 'FILLED':'filled', 'CANCELED':'canceled',
                'EXPIRED':'expired', 'EXPIRED_IN_MATCH':'expired', 'REJECTED':'rejected'}

    async def registration(self):
        balances = self._request('GET', '/fapi/v3/balance')
        usdt, = (r for r in balances if r['asset'] == 'USDT')
        config = self._request('GET', '/fapi/v1/accountConfig')
        if (usdt['accountAlias'] != self.identity.account or config['canTrade'] is not True
                or config['dualSidePosition'] is not False):
            raise Reject('Binance account or one-way trading mode mismatch')

    async def positions(self):
        rows = self._request('GET', '/fapi/v3/positionRisk')
        result = []
        for r in rows:
            if r['positionSide'] != 'BOTH':
                raise Reject('Binance hedge mode unsupported')
            if number(r['positionAmt']):
                result.append(dict(symbol=r['symbol'].removesuffix('USDT'), quantity=str(number(r['positionAmt']))))
        return result

    async def open_orders(self):
        rows = self._request('GET', '/fapi/v1/openOrders')
        if not isinstance(rows, list):
            raise Reject('invalid Binance open orders')
        return rows

    async def leverage_state(self, target):
        config, = self._request('GET', '/fapi/v1/symbolConfig', symbol=self.symbol)
        bracket, = self._request('GET', '/fapi/v1/leverageBracket', symbol=self.symbol)
        if config['symbol'] != self.symbol or bracket['symbol'] != self.symbol:
            raise Reject('Binance leverage scope mismatch')
        return observation(config['leverage'], max(number(b['initialLeverage'], True) for b in bracket['brackets']),
                           {'CROSSED':'cross', 'ISOLATED':'isolated'}[config['marginType'].upper()], target)

    async def set_leverage(self, target, mode):
        result = self._request('POST', '/fapi/v1/leverage', symbol=self.symbol, leverage=target)
        if result['symbol'] != self.symbol or result['leverage'] != target:
            raise Reject('Binance leverage unconfirmed')

    def _submit(self, order):
        raw = self._request('POST', '/fapi/v1/order', symbol=self.symbol, positionSide='BOTH', type='LIMIT',
                            side=order.side.upper(), price=format(order.price,'f'), quantity=format(order.quantity,'f'),
                            timeInForce='GTX' if order.kind == 'LIMIT' else 'IOC', newOrderRespType='ACK',
                            reduceOnly=str(order.reduce_only).lower(), newClientOrderId=order.client_id)
        if raw['clientOrderId'] != order.client_id or raw['symbol'] != self.symbol:
            raise Reject('Binance acknowledgement mismatch')
        return raw['orderId']

    def _lookup(self, client):
        return self._request('GET', '/fapi/v1/order', symbol=self.symbol, origClientOrderId=client)

    async def cancel_maker(self, client, oid):
        self._verify_id(client, oid)
        if self._owned(client)['kind'] != 'LIMIT':
            raise Reject('not an owned maker')
        self._request('DELETE', '/fapi/v1/order', symbol=self.symbol, orderId=str(oid))

    def _trades(self, oid):
        rows = self._request('GET', '/fapi/v1/userTrades', symbol=self.symbol, orderId=str(oid), limit=1000)
        if not isinstance(rows, list) or len(rows) >= 1000:
            raise Reject('incomplete Binance executions')
        return rows


class BybitPrivate(PrivatePerps):
    venue = BYBIT
    routes = {('GET', '/v5/user/query-api'), ('GET', '/v5/position/list'), ('GET', '/v5/account/info'),
              ('POST', '/v5/position/set-leverage'), ('GET', '/v5/order/realtime'), ('GET', '/v5/order/history'),
              ('POST', '/v5/order/create'), ('POST', '/v5/order/cancel'), ('GET', '/v5/execution/list')}
    statuses = {'New':'open', 'PartiallyFilled':'partially_filled', 'Filled':'filled', 'Cancelled':'canceled',
                'PartiallyFilledCanceled':'canceled', 'Rejected':'rejected', 'Deactivated':'expired'}

    def _rows(self, route, **params):
        rows, seen = [], set()
        for _ in range(32):
            page = self._request('GET', route, category='linear', **params)
            if page['category'] != 'linear' or not isinstance(page['list'], list):
                raise Reject('invalid Bybit page')
            rows.extend(page['list'])
            cursor = page['nextPageCursor']
            if not cursor:
                return rows
            if cursor in seen:
                break
            params['cursor'] = cursor
            seen.add(cursor)
        raise Reject('incomplete Bybit page sequence')

    def _position(self):
        row, = self._rows('/v5/position/list', symbol=self.symbol)
        if row['symbol'] != self.symbol or row['positionIdx'] != 0:
            raise Reject('Bybit one-way position required')
        return row

    async def registration(self):
        key = self._request('GET', '/v5/user/query-api')
        perms = key['permissions']
        if (str(key['userID']) != self.identity.account or key['apiKey'] != self.key or key['readOnly'] != 0
                or ('Order' not in perms.get('ContractTrade', []) and 'DerivativesTrade' not in perms.get('Derivatives', []))):
            raise Reject('Bybit account or derivatives key mismatch')
        self._position()

    async def leverage_state(self, target):
        row = self._position()
        mode = self._request('GET', '/v5/account/info')['marginMode']
        return observation(row['leverage'], self.market.raw['leverageFilter']['maxLeverage'],
                           {'REGULAR_MARGIN':'cross','ISOLATED_MARGIN':'isolated'}[mode], target)

    async def set_leverage(self, target, mode):
        self._request('POST', '/v5/position/set-leverage', category='linear', symbol=self.symbol,
                      buyLeverage=str(target), sellLeverage=str(target))

    async def positions(self):
        result = []
        for row in self._rows('/v5/position/list', settleCoin='USDT', limit=200):
            if row['positionIdx'] != 0 or not row['symbol'].endswith('USDT'):
                raise Reject('Bybit position mode or scope mismatch')
            size = number(row['size'], True)
            result.append(dict(symbol=row['symbol'][:-4], quantity=str(size*{'Buy':1, 'Sell':-1}[row['side']])))
        return result

    async def open_orders(self):
        return self._rows('/v5/order/realtime', settleCoin='USDT', openOnly=0, limit=50)

    def _submit(self, order):
        row = self._request('POST', '/v5/order/create', category='linear', symbol=self.symbol,
                            side=order.side.capitalize(), orderType='Limit', qty=format(order.quantity,'f'),
                            price=format(order.price,'f'), timeInForce='PostOnly' if order.kind == 'LIMIT' else 'IOC',
                            positionIdx=0, reduceOnly=order.reduce_only, orderLinkId=order.client_id)
        if row['orderLinkId'] != order.client_id:
            raise Reject('Bybit acknowledgement mismatch')
        return row['orderId']

    def _lookup(self, client):
        params = dict(symbol=self.symbol, orderLinkId=client)
        rows = self._rows('/v5/order/realtime', **params)
        if not rows:
            rows = self._rows('/v5/order/history', **params)
        if not rows:
            raise VenueReadError('read_not_found')
        row, = rows
        return row

    async def cancel_maker(self, client, oid):
        self._verify_id(client, oid)
        if self._owned(client)['kind'] != 'LIMIT':
            raise Reject('not an owned maker')
        self._request('POST', '/v5/order/cancel', category='linear', symbol=self.symbol, orderId=str(oid))

    def _trades(self, oid):
        return self._rows('/v5/execution/list', symbol=self.symbol, orderId=str(oid), limit=100)
