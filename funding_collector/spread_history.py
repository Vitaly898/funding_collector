"""Public trade candles and aligned 15-minute closing spreads."""
from collections import OrderedDict
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from http.client import IncompleteRead
import json
import math
import re
import threading
import time
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .aster import BASE_URL as ASTER_URL
from .usdt_perps import BINANCE, BYBIT, ORIGINS
from .domain import Reject, number
from .entropy import INFO_URL
from .extended import BASE_URL as EXTENDED_URL
from .live_markets import ASTER, ENT, EVEDEX, EXT, HL, LIGHTER, SUPPORTED, MarketDirectory
from .public import DEPLOYMENTS, NoRedirect
from .spread_analysis import INTERVAL_SECONDS, analysis_parameters, analyze_spread

LOOKBACK_SECONDS = 28 * 86400
MAX_POINTS = 10_000
MAX_BYTES = 1_000_000
EVEDEX_MARKET_DATA = 'https://market-data-api.evedex.com/api'


def validate_scope(primary, hedge, primary_symbol, hedge_symbol, side):
    if (primary not in SUPPORTED or hedge not in SUPPORTED or primary == hedge
            or side not in ('buy', 'sell')
            or not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}', symbol)
                       for symbol in (primary_symbol, hedge_symbol))):
        raise ValueError('invalid spread history scope')
    for venue, symbol in ((primary, primary_symbol), (hedge, hedge_symbol)):
        if (venue == HL and ':' in symbol) or (venue == ENT and not symbol.startswith('io:')):
            raise ValueError('invalid spread history namespace')


def read_spread_history(root, primary, hedge, primary_symbol, hedge_symbol, side):
    validate_scope(primary, hedge, primary_symbol, hedge_symbol, side)
    directory = (root / 'spread-history').resolve()
    path = (directory / primary / primary_symbol / hedge / hedge_symbol / (side + '.json')).resolve()
    if not path.is_relative_to(directory):
        raise ValueError('invalid spread history path')
    try:
        with path.open('rb') as source:
            data = source.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {'points': []}
    if len(data) > MAX_BYTES:
        raise ValueError('spread history is too large')
    payload = json.loads(data)
    if not isinstance(payload, dict) or set(payload) != {'points'}:
        raise ValueError('invalid spread history')
    points = payload['points']
    if not isinstance(points, list) or len(points) > MAX_POINTS:
        raise ValueError('invalid spread history points')
    previous = 0
    for point in points:
        if not isinstance(point, list) or len(point) != 2:
            raise ValueError('invalid spread history point')
        timestamp, spread_pct = point
        if (type(timestamp) is not int or not previous < timestamp <= 253402300799
                or timestamp % INTERVAL_SECONDS
                or type(spread_pct) not in (int, float)
                or not -100 < spread_pct <= 1_000_000 or not math.isfinite(spread_pct)):
            raise ValueError('invalid spread history value')
        previous = timestamp
    return payload


def _request(url, *, params=None, payload=None, bearer=None):
    if params:
        url += '?' + urlencode(params)
    body = None if payload is None else json.dumps(payload).encode()
    headers = {'User-Agent': 'funding-collector-read-only/0.1', 'Content-Type': 'application/json'}
    if bearer is not None:
        headers['Authorization'] = 'Bearer ' + bearer
    opener = build_opener(NoRedirect())
    with opener.open(Request(url, data=body, headers=headers), timeout=10) as response:
        data = response.read(4_000_001)
    if len(data) > 4_000_000:
        raise ValueError('candle response too large')
    return json.loads(data)


def _candles(directory, venue, symbol, start, end, *, seconds=INTERVAL_SECONDS, asset_id=None):
    interval = {900:'15m', 3600:'1h'}[seconds]
    if venue == EVEDEX:
        # The exchange chart obtains a guest token without an account or trading key.
        token = _request(EVEDEX_MARKET_DATA + '/auth')['accessToken']
        url = EVEDEX_MARKET_DATA + '/history/' + quote(symbol, safe='') + '/list'
        candles = []
        for cursor in range(start, end, 1000 * seconds):
            stop = min(end, cursor + 1000 * seconds)
            data = _request(url, bearer=token, params={
                'group': interval, 'after': datetime.fromtimestamp(cursor, timezone.utc).isoformat(),
                'before': datetime.fromtimestamp(stop - 1, timezone.utc).isoformat(),
                'limit': (stop - cursor) // seconds, 'fillingGaps': 'false'})
            # Wire order: opening timestamp, open, close, high, low, quote volume, base volume.
            candles.extend((row[0], row[2]) for row in data if number(row[6]) > 0)
        return candles
    if venue in (HL, ENT):
        rows = _request(INFO_URL, payload={'type': 'candleSnapshot', 'req': {
            'coin': symbol, 'interval': interval, 'startTime': start * 1000, 'endTime': end * 1000 - 1}})
        if any(row['s'] != symbol or row['i'] != interval or row['T'] != row['t'] + seconds*1000-1
               for row in rows):
            raise ValueError('unexpected Hyperliquid candle scope')
        return [(row['t'], row['c']) for row in rows]
    if venue in LIGHTER:
        if asset_id is None:
            listings = directory.venue(venue)['markets']
            market, = (row for row in listings if row['symbol'] == symbol and row['supported'])
            asset_id = market['asset_id']
        url = DEPLOYMENTS[LIGHTER[venue]].base_url + '/candles'
        candles = []
        for cursor in range(start, end, 500 * seconds):
            stop = min(end, cursor + 500 * seconds)
            data = _request(url, params={
                'market_id': asset_id, 'resolution': interval, 'start_timestamp': cursor * 1000,
                'end_timestamp': stop * 1000 - 1, 'count_back': (stop - cursor) // seconds})
            if data['code'] != 200 or data['r'] != interval:
                raise ValueError('unexpected Lighter candle scope')
            candles.extend((row['t'], row['c']) for row in data['c']
                           if cursor * 1000 <= row['t'] < stop * 1000)
        return candles
    if venue == BYBIT:
        candles = []
        for cursor in range(start, end, 1000 * seconds):
            stop = min(end, cursor+1000*seconds)
            raw = _request(ORIGINS[BYBIT]+'/v5/market/kline', params=dict(category='linear', symbol=symbol,
                           interval=str(seconds//60), start=cursor*1000, end=stop*1000-1, limit=1000))
            if raw['retCode'] != 0 or raw['result']['symbol'] != symbol or raw['result']['category'] != 'linear':
                raise ValueError('Bybit candle scope mismatch')
            candles.extend((int(row[0]), row[4]) for row in raw['result']['list'])
        return candles
    if venue in (ASTER, BINANCE):
        candles = []
        batch = 1500 * seconds
        for cursor in range(start, end, batch):
            rows = _request((ASTER_URL if venue == ASTER else ORIGINS[BINANCE]) + '/fapi/v1/klines', params={
                'symbol': symbol, 'interval': interval, 'startTime': cursor * 1000,
                'endTime': min(end, cursor + batch) * 1000 - 1, 'limit': 1500})
            candles.extend((row[0], row[4]) for row in rows)
        return candles
    if venue == EXT:
        url = EXTENDED_URL + '/info/candles/' + quote(symbol, safe='') + '/trades'
        data = _request(url, params={'interval': 'PT1H' if seconds==3600 else 'PT15M', 'limit': (end - start) // seconds,
                                    'endTime': end * 1000 - 1})
        if data['status'] != 'OK':
            raise ValueError('Extended candles unavailable')
        return [(row['T'], row['c']) for row in data['data']]
    raise ValueError('unsupported candle venue')


def _closed_prices(rows, start, end, *, seconds=INTERVAL_SECONDS):
    prices = {}
    for opened, close in rows:
        if type(opened) is not int or opened % (1000 * seconds):
            raise ValueError('invalid candle timestamp')
        if not start * 1000 <= opened < end * 1000:
            continue
        price = number(close, positive=True)
        timestamp = opened // 1000 + seconds
        if not math.isfinite(float(price)) or float(price) == 0 or timestamp in prices:
            raise ValueError('invalid or duplicate candle')
        prices[timestamp] = price
    return prices


class CandleHistory:
    """Share in-flight public reads and reuse candles until the next closed bar."""

    def __init__(self, root):
        self.root = root
        self.directory = MarketDirectory(root / 'market-directory')
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='candles')

    def _load(self, venue, symbol, start, end):
        try:
            rows = _candles(self.directory, venue, symbol, start, end)
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if isinstance(error, HTTPError) and (error.code not in (502, 503, 504) or error.headers.get('Retry-After')):
                raise
            rows = _candles(self.directory, venue, symbol, start, end)
        return _closed_prices(rows, start, end)

    def _submit(self, venue, symbol, start, end):
        key = (venue, symbol, start, end)
        with self.lock:
            future = self.cache.get(key)
            if future is not None and future.done() and (future.cancelled() or future.exception() is not None):
                del self.cache[key]
                future = None
            if future is None:
                if len(self.cache) >= 64:
                    oldest = next((item for item, job in self.cache.items() if job.done()), None)
                    if oldest is None:
                        raise Reject('candle requests busy')
                    self.cache.pop(oldest)
                future = self.pool.submit(self._load, venue, symbol, start, end)
                self.cache[key] = future
            self.cache.move_to_end(key)
            return key, future

    def spread(self, primary, hedge, primary_symbol, hedge_symbol, side, *,
               period_days=None, history_entry_pct=None, history_exit_pct=None):
        scope = (primary, hedge, primary_symbol, hedge_symbol, side)
        validate_scope(*scope)
        params = (period_days, history_entry_pct, history_exit_pct)
        analyze = any(p is not None for p in params)
        if analyze:
            params = analysis_parameters(*params)
        # Allow a few seconds for the just-closed bar to reach both public APIs.
        end = int((time.time() - 30) // INTERVAL_SECONDS) * INTERVAL_SECONDS
        lookback = params[0] * 86400 if analyze else LOOKBACK_SECONDS
        payload = self._aligned(scope, end - lookback, end)
        if analyze:
            payload.update(analyze_spread(payload['points'], *params,
                                          end=end if payload['source'] == 'exchanges' else None))
        return payload

    def _aligned(self, scope, start, end):
        primary, hedge, primary_symbol, hedge_symbol, side = scope
        reads = []
        try:
            reads.append(self._submit(primary, primary_symbol, start, end))
            reads.append(self._submit(hedge, hedge_symbol, start, end))
            _, pending = wait([future for _, future in reads], timeout=23)
            if pending:
                raise TimeoutError('public candles timed out')
            first, second = (future.result() for _, future in reads)
        except (OSError, IncompleteRead, KeyError, IndexError, TypeError, ValueError, Reject, RuntimeError, CancelledError):
            with self.lock:
                for key, future in reads:
                    failed = future.cancelled() or future.done() and future.exception() is not None
                    if failed and self.cache.get(key) is future:
                        self.cache.pop(key)
            saved = read_spread_history(self.root, *scope)
            if saved['points']:
                return dict(saved, source='saved')
            raise Reject('public candles unavailable') from None
        long, short = (first, second) if side == 'buy' else (second, first)
        # Compare decimal closing prices before converting to the chart's JSON
        # number. Binary division can otherwise turn an exact +0.30% into a miss.
        points = [[stamp, float((short[stamp] - long[stamp]) * 100 / long[stamp])]
                  for stamp in sorted(long.keys() & short.keys())]
        return dict(points=points, source='exchanges')

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
