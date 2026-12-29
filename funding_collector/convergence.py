"""Hourly native-perp excursions. Timestamps denote UTC candle closes, in seconds."""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from .domain import Reject, number
from .spread_history import _candles, _closed_prices

HOUR = 3600
WINDOW = 168
HORIZON = 72 * HOUR


def validate_settings(config, *, allow_old_draft=False):
    import re
    from .live import Identity
    from .live_markets import SUPPORTED, _preview_amount

    fields = {'identity', 'legs', 'notional_usd'}
    old = allow_old_draft and isinstance(config, dict) and set(config) == fields | {'stop_loss_usd'}
    if not isinstance(config, dict) or (not old and set(config) != fields | {'leverage'}):
        raise Reject('invalid convergence settings')
    identity = Identity(**config['identity'])
    legs = config['legs']
    if identity.deployment not in SUPPORTED or not isinstance(legs, list) or len(legs) != 2:
        raise Reject('one supported account and two contracts required')
    for leg in legs:
        if (not isinstance(leg, dict) or set(leg) != {'symbol', 'asset_id'}
                or not isinstance(leg['symbol'], str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}', leg['symbol'])
                or not re.fullmatch(r'0|[1-9][0-9]{0,77}', str(leg['asset_id']))):
            raise Reject('invalid convergence contract')
    if any(str(legs[0][key]) == str(legs[1][key]) for key in ('symbol', 'asset_id')):
        raise Reject('distinct convergence contracts required')
    amount = _preview_amount(config['notional_usd'])
    if old:
        _preview_amount(config['stop_loss_usd'])
    elif amount is None or type(config['leverage']) is not int or config['leverage'] < 1:
        raise Reject('positive notional and integer leverage required')
    return identity


def hourly_logs(venue, leg, end, count):
    start = end - count * HOUR
    rows = _candles(None, venue, leg['symbol'], start, end, seconds=HOUR, asset_id=leg['asset_id'])
    prices = _closed_prices(rows, start, end, seconds=HOUR)
    if len(prices) != count:
        raise Reject('incomplete hourly closes')
    return [math.log(prices[t]) for t in range(start+HOUR, end+1, HOUR)]


def hourly_spreads(config, end, *, count=WINDOW+720):
    # Match the screener's initialization as well as its rolling baseline.
    with ThreadPoolExecutor(max_workers=2) as pool:
        venue = config['identity']['deployment']
        a, b = pool.map(lambda leg: hourly_logs(venue, leg, end, count), config['legs'])
    return [x - y for x, y in zip(a, b)]


def latest_signal(spreads, end):
    active = previous = None
    for i in range(WINDOW, len(spreads)):
        at = end - (len(spreads) - 1 - i) * HOUR
        baseline = spreads[i-WINDOW:i]
        center = sum(baseline) / WINDOW
        sigma = math.sqrt(sum((v - center)**2 for v in baseline) / WINDOW)
        delta = spreads[i] - center
        side = 0
        if abs(math.expm1(delta)) >= .01 and abs(delta) >= 2 * sigma:
            side = 1 if delta > 0 else -1
        if active:
            if side_at_target(active, spreads[i]) or at >= active['deadline']:
                active = None
        elif side and previous is not None and previous != side:
            active = dict(side=side, center=center, target=math.exp(center), at=at, deadline=at+HORIZON)
        previous = side
    return active if active and active['at'] == end else None


def side_at_target(signal, spread):
    return signal['side'] * (spread - signal['center']) <= 0


def target_reached(signal, spreads, end):
    return any(side_at_target(signal, spread) for i, spread in enumerate(reversed(spreads))
               if signal['at'] < end - i * HOUR <= signal['deadline'])


def inventory(fills, leg):
    return sum((number(f['quantity']) * (1 if f['side'] == 'buy' else -1)
                for f in fills if f['leg'] == leg), Decimal(0))


def cash_flow(fills):
    return sum((number(f['price']) * number(f['quantity']) * (1 if f['side'] == 'sell' else -1)
                for f in fills), Decimal(0))


def quote(sample, side, *, notional=None, quantity=None, maker=False):
    market, book, _ = sample
    bid, ask = (book.sides[key][0][0] for key in ('bids', 'asks'))
    price = (bid if side == 'buy' else ask) if maker else (ask if side == 'buy' else bid)
    if quantity is None:
        quantity = (notional / price // market.size_step) * market.size_step
    depth = book.walk(side, quantity, time.time(), 3)
    if not maker:
        price = depth['worst_price']
        if notional is not None:
            # Keep even the worst allowed IOC fill inside the approved USD amount.
            quantity = min(quantity, (notional / price // market.size_step) * market.size_step)
    market.validate(quantity, price)
    mid = (bid + ask) / 2
    if abs(price / mid - 1) > Decimal('.005'):
        raise Reject('book protection exceeds 50 bps')
    return dict(quantity=str(quantity), price=str(price), reference_price=str(mid), side=side,
                kind='LIMIT' if maker else 'MARKET')
