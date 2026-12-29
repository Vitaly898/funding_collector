"""Public metadata and books for linear USDT perpetuals on Binance and Bybit."""
import hashlib
import re
import threading
import time
from urllib.parse import urlencode

from .domain import Book, Instrument, Reject, number

BINANCE = 'binance-usdm-mainnet'
BYBIT = 'bybit-linear-mainnet'
ORIGINS = {BINANCE: 'https://fapi.binance.com', BYBIT: 'https://api.bybit.com'}


def wire_symbol(symbol):
    return isinstance(symbol, str) and re.fullmatch(r'[A-Za-z0-9]{1,28}USDT', symbol) is not None


def market_id(venue, symbol):
    if venue not in ORIGINS or not wire_symbol(symbol):
        raise Reject('invalid USDT market identity')
    return int.from_bytes(hashlib.sha256((venue+':'+symbol).encode()).digest(), 'big')


class Perpetual(Instrument):
    def __init__(self, venue, row):
        symbol = row['symbol']
        if not wire_symbol(symbol):
            raise Reject('invalid USDT contract')
        if venue == BINANCE:
            base = row['baseAsset']
            if (row['contractType'] != 'PERPETUAL' or row['status'] != 'TRADING'
                    or row['marginAsset'] != 'USDT' or row['quoteAsset'] != 'USDT' or row['pair'] != symbol
                    or 'LIMIT' not in row['orderTypes'] or not {'GTX', 'IOC'} <= set(row['timeInForce'])):
                raise Reject('unsupported Binance perpetual')
            filters = {f['filterType']: f for f in row['filters']}
            if len(filters) != len(row['filters']):
                raise Reject('ambiguous Binance filters')
            lot, price = filters['LOT_SIZE'], filters['PRICE_FILTER']
            step, tick = lot['stepSize'], price['tickSize']
            minimum, maximum = lot['minQty'], lot['maxQty']
            min_quote = filters['MIN_NOTIONAL']['notional']
        elif venue == BYBIT:
            base = row['baseCoin']
            if (row['contractType'] != 'LinearPerpetual' or row['status'] != 'Trading'
                    or row['quoteCoin'] != 'USDT' or row['settleCoin'] != 'USDT' or row.get('isPreListing')):
                raise Reject('unsupported Bybit perpetual')
            lot, price = row['lotSizeFilter'], row['priceFilter']
            step, tick = lot['qtyStep'], price['tickSize']
            minimum, maximum = lot['minOrderQty'], lot['maxOrderQty']
            min_quote = lot['minNotionalValue']
        else:
            raise Reject('unknown perpetual venue')
        if symbol != base+'USDT':
            raise Reject('contract unit mismatch')
        # Neither API routes trades by a numeric market index. Bind the exact
        # venue and wire symbol to a stable local SessionSpec ID.
        identity = market_id(venue, symbol)
        super().__init__(symbol, identity, base, 'USD', 'linear_perpetual', 'base', 1, True,
                         step, tick, minimum, min_quote, raw=row)
        self.max_size = number(maximum, True)
        self.low = number(price['minPrice'], True)
        self.high = number(price['maxPrice'], True)

    def validate(self, qty, price):
        super().validate(qty, price)
        if number(qty) > self.max_size or not self.low <= number(price) <= self.high:
            raise Reject('quantity or price outside contract bounds')

    def market_ioc_price(self, quantity, side, executable_price):
        self.validate(quantity, executable_price)
        return number(executable_price, True)


class PublicPerps:
    # exchangeInfo has no per-symbol route. Keep one short-lived copy per
    # process rather than downloading/archiving megabytes for every book tick.
    _binance_catalog = None
    _catalog_lock = threading.Lock()

    def __init__(self, venue, artifacts):
        if venue not in ORIGINS:
            raise Reject('unknown perpetual venue')
        self.venue = venue

    def valid_route(self, route, params):
        symbol = wire_symbol(params.get('symbol'))
        if self.venue == BINANCE:
            return ((route == 'fapi/v1/exchangeInfo' and not params) or
                    (route == 'fapi/v1/depth' and symbol and params == dict(symbol=params['symbol'], limit=100)))
        if params.get('category') != 'linear':
            return False
        if route == 'v5/market/orderbook':
            return symbol and set(params) == {'category', 'symbol', 'limit'} and params['limit'] == 100
        return (route == 'v5/market/instruments-info' and
                (symbol and set(params) == {'category', 'symbol'} or params.get('limit') == 1000
                 and set(params) <= {'category', 'limit', 'cursor'}))

    def get(self, route, **params):
        from .funding_monitor import _read
        if not self.valid_route(route, params):
            raise Reject('invalid futures market data route')
        url = ORIGINS[self.venue]+'/'+route
        raw, at = _read(url+('?'+urlencode(params) if params else ''))
        if not isinstance(raw, dict) or (raw.get('retCode') != 0 if self.venue == BYBIT else 'code' in raw):
            raise Reject('public futures data unavailable')
        return raw, at

    def _bybit_rows(self, params):
        raw, at = self.get('v5/market/instruments-info', category='linear', **params)
        result = raw['result']
        if result['category'] != 'linear':
            raise Reject('unexpected Bybit product')
        return result, at

    def catalog(self):
        if self.venue == BINANCE:
            with self._catalog_lock:
                cached = self._binance_catalog
                if cached is not None and 0 <= time.time()-cached['observed_at_unix_s'] < 15:
                    return cached
                raw, at = self.get('fapi/v1/exchangeInfo')
                type(self)._binance_catalog = dict(markets=raw['symbols'], observed_at_unix_s=at)
                return self._binance_catalog
        rows, times, seen = [], [], set()
        params = dict(limit=1000)
        for _ in range(32):
            page, at = self._bybit_rows(params)
            rows.extend(page['list'])
            times.append(at)
            cursor = page['nextPageCursor']
            if not cursor:
                return dict(markets=rows, observed_at_unix_s=min(times))
            if cursor in seen:
                break
            seen.add(cursor)
            params['cursor'] = cursor
        raise Reject('incomplete Bybit catalog')

    def snapshot(self, symbol):
        if not wire_symbol(symbol):
            raise Reject('invalid USDT symbol')
        if self.venue == BINANCE:
            rows = self.catalog()['markets']
            book, at = self.get('fapi/v1/depth', symbol=symbol, limit=100)
            bids, asks, timestamp = book['bids'], book['asks'], book['T']
        else:
            page, _ = self._bybit_rows(dict(symbol=symbol))
            rows = page['list']
            raw, at = self.get('v5/market/orderbook', category='linear', symbol=symbol, limit=100)
            book = raw['result']
            if book['s'] != symbol:
                raise Reject('Bybit book symbol mismatch')
            bids, asks, timestamp = book['b'], book['a'], book['ts']
        market_row, = (r for r in rows if r['symbol'] == symbol)
        if type(timestamp) is not int or not 0 < timestamp <= (time.time()+2)*1000:
            raise Reject('invalid depth timestamp')
        levels = {side: [dict(price=p, remaining_base_amount=q) for p,q in values]
                  for side,values in [('bids', bids), ('asks', asks)]}
        return (Perpetual(self.venue, market_row), Book(levels, min(at, timestamp/1000)),
                dict(base_url=ORIGINS[self.venue], price_currency='USDT'))
