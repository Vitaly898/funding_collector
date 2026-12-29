"""Read-only public funding estimates. Positive venue rates mean the long pays."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from email.utils import parsedate_to_datetime
import json
import os
import re
import tempfile
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .domain import Reject, number
from .live import DEPLOYMENTS
from .live_markets import ASTER, ENT, EXT, HL, LIGHTER, MarketDirectory, public_symbol
from .public import NoRedirect
from .strategy_archive import FUNDING_OBSERVATIONS, read_private, sync
from .usdt_perps import BINANCE, ORIGINS, market_id


POLL_SECONDS = 60
MAX_GAP = 2 * POLL_SECONDS


def _read(url, payload=None):
    started = time.time()
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                      headers={'Content-Type': 'application/json', 'Cache-Control': 'no-cache',
                               'User-Agent': 'funding-collector-read-only/0.1'})
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        body = response.read(4_000_001)
        if len(body) > 4_000_000:
            raise Reject('funding response too large')
        age = number(response.headers.get('Age', 0))
        if age < 0:
            raise Reject('invalid cache age')
        at = started - float(age)
        if response.headers.get('Date'):
            at = min(at, parsedate_to_datetime(response.headers['Date']).timestamp())
        return json.loads(body, parse_float=Decimal), at


def _lighter_stats(deployment, market_id):
    import websocket
    url = DEPLOYMENTS[deployment][0].replace('https:', 'wss:') + '/stream?readonly=true'
    with closing(websocket.create_connection(url, timeout=5, redirect_limit=0)) as ws:
        ws.send(json.dumps(dict(type='subscribe', channel=f'market_stats/{market_id}')))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            ws.settimeout(max(.01, deadline - time.monotonic()))
            message = json.loads(ws.recv())
            if message.get('type') == 'ping':
                ws.send('{"type":"pong"}')
            if (message.get('channel') == f'market_stats:{market_id}' and
                    message.get('type') in ('subscribed/market_stats', 'update/market_stats')):
                return message['market_stats'], float(number(message['timestamp'], True) / 1000)
    raise Reject('current market stats unavailable')


def _one(rows):
    result, = rows
    return result


class PublicFundingRates:
    """Only public endpoints on the requested deployments; no account or fee reads."""
    def __init__(self, *, read=_read, lighter_stats=_lighter_stats, clock=time.time):
        self.read = read
        self.lighter_stats = lighter_stats
        self.clock = clock

    def _hypercore(self, dep, symbol):
        url = DEPLOYMENTS[dep][0] + '/info'
        dex = 'io' if dep == ENT else ''
        if bool(dex) != symbol.startswith('io:') or (not dex and ':' in symbol):
            raise Reject('wrong funding namespace')
        (meta, contexts), at = self.read(url, dict(type='metaAndAssetCtxs', dex=dex))
        index, market = _one((i, m) for i, m in enumerate(meta['universe']) if m['name'] == symbol)
        if len(contexts) != len(meta['universe']) or market.get('isDelisted'):
            raise Reject('funding context mismatch')
        asset_id = index
        if dex:
            dexs, dex_at = self.read(url, dict(type='perpDexs'))
            dex_index = _one(i for i, d in enumerate(dexs) if d and d['name'] == dex)
            if dex_index < 1:
                raise Reject('invalid dex index')
            asset_id += 100000 + dex_index * 10000
            at = min(at, dex_at)
        ctx = contexts[index]
        # HyperCore uses oracle, rather than mark, for its hourly funding payment.
        return asset_id, ctx['funding'], 1, ctx['oraclePx'], at, 'metaAndAssetCtxs'

    def _lighter(self, dep, symbol, asset_id):
        if asset_id is None:
            from .public import resolve_market
            raw, _ = self.read(DEPLOYMENTS[dep][0] + '/api/v1/orderBookDetails')
            asset_id = resolve_market(raw, symbol).market_id
        stats, at = self.lighter_stats(dep, int(asset_id))
        if stats['market_id'] != int(asset_id) or stats['symbol'] != symbol:
            raise Reject('funding stats outside market scope')
        # market_stats publishes the upcoming *hourly percentage*, unlike the
        # cross-venue REST comparison or the last settled `funding_rate`.
        return asset_id, number(stats['current_funding_rate']) / 100, 1, stats['index_price'], at, 'market_stats'

    def _aster(self, symbol):
        from .aster import BASE_URL, local_market_id
        ident = local_market_id(symbol)
        query = '?' + urlencode({'symbol': symbol})
        mark, at = self.read(BASE_URL + '/fapi/v3/premiumIndex' + query)
        config, config_at = self.read(BASE_URL + '/fapi/v3/fundingInfo' + query)
        if mark['symbol'] != symbol:
            raise Reject('funding mark outside market scope')
        if 'nextFundingTime' in mark and number(mark['nextFundingTime'])/1000 <= self.clock():
            raise Reject('expired Aster funding estimate')
        interval = _one(r for r in config if r['symbol'] == symbol)['fundingIntervalHours']
        at = min(at, config_at, float(number(mark['time'], True)/1000))
        return ident, mark['lastFundingRate'], interval, mark['markPrice'], at, 'premiumIndex/fundingInfo'

    def _extended(self, symbol):
        from .extended import BASE_URL, private_market
        raw, at = self.read(BASE_URL + '/info/markets?' + urlencode({'market': symbol}))
        if raw['status'] != 'OK':
            raise Reject('funding metadata unavailable')
        row = _one(r for r in raw['data'] if r['name'] == symbol)
        market = private_market(row)
        stats = row['marketStats']
        if 'nextFundingRate' in stats and number(stats['nextFundingRate'])/1000 <= self.clock():
            raise Reject('expired Extended funding estimate')
        return market.market_id, stats['fundingRate'], 1, stats['markPrice'], at, 'marketStats'

    def _usdt(self, venue, symbol):
        ident = market_id(venue, symbol)
        url = ORIGINS[venue]
        if venue == BINANCE:
            row, at = self.read(url+'/fapi/v1/premiumIndex?'+urlencode(dict(symbol=symbol)))
            overrides, _ = self.read(url+'/fapi/v1/fundingInfo')
            intervals = [r['fundingIntervalHours'] for r in overrides if r['symbol'] == symbol]
            hours = _one(intervals) if intervals else 8
            rate, timestamp, source = row['lastFundingRate'], row['time'], 'premiumIndex/fundingInfo'
        else:
            data, at = self.read(url+'/v5/market/tickers?'+urlencode(dict(category='linear', symbol=symbol)))
            if data['retCode'] != 0 or data['result']['category'] != 'linear':
                raise Reject('invalid linear funding data')
            row = _one(data['result']['list'])
            hours, rate, timestamp, source = row['fundingIntervalHour'], row['fundingRate'], data['time'], 'tickers'
        if row['symbol'] != symbol or number(row['nextFundingTime'])/1000 <= self.clock():
            raise Reject('expired or mismatched funding estimate')
        return ident, rate, hours, row['markPrice'], min(at, float(number(timestamp)/1000)), source

    def _leg(self, dep, symbol, asset_id):
        row = dict(deployment=dep, symbol=symbol, asset_id=None if asset_id is None else str(asset_id),
                   at=None, rate_per_hour=None, reference_price=None, interval_hours=None, source=None)
        try:
            if dep in (HL, ENT):
                sample = self._hypercore(dep, symbol)
            elif dep in LIGHTER:
                sample = self._lighter(dep, symbol, asset_id)
            elif dep == ASTER:
                sample = self._aster(symbol)
            elif dep == EXT:
                sample = self._extended(symbol)
            elif dep in ORIGINS:
                sample = self._usdt(dep, symbol)
            ident, fraction, hours, price, at, source = sample
            if asset_id is not None and str(ident) != str(asset_id):
                raise Reject('funding asset id mismatch')
            if not 0 <= self.clock() - at <= POLL_SECONDS:
                raise Reject('stale funding estimate')
            hourly = number(fraction) / number(hours, True)
            row.update(asset_id=str(ident), at=at, rate_per_hour=str(hourly),
                       reference_price=str(number(price, True)), interval_hours=str(hours), source=source)
        except Exception:
            # A missing read must not turn a single reported leg into a pair estimate.
            pass
        return row

    def pair(self, primary, hedge, primary_symbol, hedge_symbol, side='buy', *,
             primary_asset_id=None, hedge_asset_id=None):
        MarketDirectory.deployments(primary, hedge)
        if side not in ('buy', 'sell') or not all(isinstance(s, str) and
                re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}', s) for s in (primary_symbol, hedge_symbol)):
            raise Reject('invalid pair funding scope')
        with ThreadPoolExecutor(max_workers=2) as pool:
            legs = list(pool.map(self._leg, (primary, hedge), (primary_symbol, hedge_symbol),
                                 (primary_asset_id, hedge_asset_id)))
        result = dict(legs=legs, side=side, at=None, bps_hr=None, usd_per_base_hr=None, reference_price=None)
        if any(leg['at'] is None for leg in legs):
            return result
        at = min(leg['at'] for leg in legs)
        if not 0 <= self.clock() - at <= POLL_SECONDS:
            return result
        long, short = legs if side == 'buy' else reversed(legs)
        lr, sr = number(long['rate_per_hour']), number(short['rate_per_hour'])
        lp, sp = number(long['reference_price']), number(short['reference_price'])
        result.update(at=at, bps_hr=str((sr-lr)*10000), usd_per_base_hr=str(sr*sp-lr*lp),
                      reference_price=str(max(lp, sp)))
        return result


def strategy_pair(config):
    """Convert the signer's canonical base symbols to exact public wire names."""
    scopes = []
    for spec in config.specs:
        dep = spec.identity.deployment
        symbol = public_symbol(dep, spec.symbol)
        scopes.append((dep, symbol, spec.asset_id))
    (p, ps, pi), (h, hs, hi) = scopes
    return dict(primary=p, hedge=h, primary_symbol=ps, hedge_symbol=hs, side=config.intent['side'],
                primary_asset_id=pi, hedge_asset_id=hi)


def _hour(samples, end):
    """Time-weighted previous rate, bracketed by consecutive valid observations."""
    covered = Decimal(0)
    weighted = Decimal(0)
    end = number(end)
    for (a, value), (b, next_value) in zip(samples, samples[1:]):
        a, b = number(a), number(b)
        if value is None or next_value is None or b-a > MAX_GAP:
            continue
        duration = max(0, min(b, end) - max(a, end-3600))
        covered += duration
        weighted += duration * number(value)
    return float(covered), weighted / covered if covered == 3600 else None


def paid_fees(state):
    """Canonical confirmed fills only. Journal/analytics aggregates repeat these fees."""
    from .domain import exact_sum
    from .trade_history import USD_CURRENCIES
    fills = [f for phase in (state, state.get('exit') or {}) for label in ('primary', 'hedge')
             for f in phase.get('fills', {}).get(label, [])]
    known = [number(f['fee']) for f in fills if f.get('fee') is not None and f.get('fee_currency') in USD_CURRENCIES]
    complete = bool(fills) and len(known) == len(fills)
    amount = str(exact_sum(known)) if known else None
    return dict(paid_fees_known_usd=amount, paid_fees_usd=amount if complete else None, fees_complete=complete)


class FundingMonitor:
    """One bounded private observation file in the strategy's archived worker dir."""
    def __init__(self, folder, strategy_id, reference_quantity, *, launched_at=None):
        self.folder = folder
        self.path = folder/FUNDING_OBSERVATIONS
        self.quantity = number(reference_quantity, True)
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.data = dict(id=strategy_id, reference_quantity=str(self.quantity), launched_at=launched_at,
                         start=None, current=None, samples=[])
        if self.path.is_file():
            saved = read_private(self.path)
            if saved['id'] != strategy_id or number(saved['reference_quantity']) != self.quantity:
                raise Reject('funding monitor scope mismatch')
            self.data = saved

    def close(self):
        with self.lock:
            self.stopped.set()

    def observe(self, pair, now, *, startup=False):
        with self.lock:
            if self.stopped.is_set():
                return
            data = self.data
            observed = pair.get('at')
            value = pair.get('usd_per_base_hr')
            if observed is None or value is None or not 0 <= now-observed <= POLL_SECONDS:
                pair, value, observed = None, None, now
            else:
                pair = deepcopy(pair)
            # A restart or the first good read after an outage is never the launch.
            if (startup and not data['samples'] and data['launched_at'] is not None and
                    0 <= now-data['launched_at'] <= POLL_SECONDS):
                data['start'] = pair
                observed = max(observed, data['launched_at'])
            samples = data['samples']
            if samples and observed < samples[-1][0]:
                # Delayed/out-of-order current data cannot cover a newer interval.
                pair, value, observed = None, None, now
            data['current'] = pair
            data['samples'] = [(at, v) for at, v in samples if observed-3600-MAX_GAP <= at < observed]
            data['samples'].append((observed, value))
            self.folder.mkdir(mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.folder)
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump(data, stream, allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, self.path)
                sync(self.folder)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    def project(self, now, *, held_quantity=None, exiting=False):
        with self.lock:
            data = self.data
            start, current = deepcopy((data['start'], data['current']))
            if current and not 0 <= now-current['at'] <= MAX_GAP:
                current = None
            end = current['at'] if current else now
            covered, avg = _hour(data['samples'], end)
            launched_at = data['launched_at']
        q = self.quantity
        initial = number(start['usd_per_base_hr'])*q if start else None
        per_base = number(current['usd_per_base_hr']) if current else None
        current_income = per_base*q if current else None
        held = number(held_quantity) if held_quantity is not None else None
        actual = per_base*held if current and held is not None else None
        scenario = initial*96 if initial is not None else None
        budget = scenario*Decimal('.30') if scenario is not None and scenario > 0 else None
        threshold = scenario*Decimal('.10') if budget is not None else None
        loss = max(0, -actual*8) if actual is not None else None
        average = avg*q if avg is not None else None
        warnings = []
        if current and held is not None and held > 0 and not exiting:
            if initial is not None and initial > 0 and 0 <= current_income <= initial*Decimal('.70'):
                warnings.append(dict(code='income_drop_30pct', level='warning'))
            if current_income < 0:
                warnings.append(dict(code='negative_current', level='warning'))
                if average is not None and average < 0:
                    warnings.append(dict(code='negative_hour', level='suggest_exit'))
                if threshold is not None and loss > threshold:
                    warnings.append(dict(code='loss_8h', level='suggest_exit'))
        amounts = dict(start_usd_hr=initial, current_usd_hr=current_income, held_usd_hr=actual,
                       f4_start_usd=scenario, budget_usd=budget, loss_threshold_usd=threshold,
                       loss_8h_usd=loss, average_1h_usd_hr=average)
        return dict(reference_quantity=str(q), launched_at=launched_at, start=start, current=current,
                    coverage_seconds=covered, warnings=warnings,
                    actions=['start_exit', 'continue_holding', 'details'] if warnings else [],
                    **{k: str(v) if v is not None else None for k, v in amounts.items()})
