"""Read-only portfolio of saved exchange accounts. No strategy state is required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlencode

from .account_history import ENTROPY, HYPERCORE, LIGHTER
from .domain import Reject, exact_sum, number
from .evedex import LIVE as EVEDEX
from .live import DEPLOYMENTS
from .funding_monitor import _read as _timed_read


READ_ERRORS = (ValueError, KeyError, TypeError, IndexError, OSError, ArithmeticError)
INTERVAL = 300


def _read(url, payload=None):
    data, observed = _timed_read(url, payload)
    if time.time() - observed > 90:
        raise Reject('stale exchange response')
    return data


def _optional_price(value):
    return str(number(value)) if value is not None and number(value) > 0 else None


def _position(symbol, group, qty, mark, liquidation, pnl, value):
    if not isinstance(symbol, str) or not symbol or not qty:
        raise Reject('invalid open position')
    return dict(symbol=symbol, group=group, side='long' if qty > 0 else 'short', quantity=format(abs(qty), 'f'),
                price=_optional_price(mark), liquidation=_optional_price(liquidation),
                pnl=str(number(pnl)) if pnl is not None else None,
                size_usd=str(abs(number(value))) if value is not None else None)


def _unified_balances(spot, url, read):
    rows = [r for r in spot['balances'] if number(r['total'])]
    stables = {'USDC', 'USDT'}
    if all(r['coin'] in stables for r in rows):
        return [(r['coin'], number(r['total'])) for r in rows]
    meta, contexts = read(url, dict(type='spotMetaAndAssetCtxs'))
    by_name = {r['coin']: r for r in contexts}
    tokens = {r['index']: r['name'] for r in meta['tokens']}
    prices = {}
    for pair in meta['universe']:
        base, quote = pair['tokens']
        ctx = by_name.get(pair['name'])
        if ctx and tokens[quote] == 'USDC' and ctx.get('markPx'):
            prices[base] = number(ctx['markPx'], True)
    return [(r['coin'], number(r['total'])) if r['coin'] in stables
            else ('USDC', number(r['total']) * prices[r['token']]) for r in rows]


def _hl(identity, read):
    url = DEPLOYMENTS[identity.deployment][0] + '/info'
    dex = 'io' if identity.deployment == ENTROPY else ''
    user = identity.account
    state = read(url, dict(type='clearinghouseState', user=user, dex=dex))
    positions = []
    marks = {}
    if state['assetPositions']:
        try:
            meta, contexts = read(url, dict(type='metaAndAssetCtxs', dex=dex))
            if len(meta['universe']) == len(contexts):
                marks = {m['name']: c.get('markPx') for m, c in zip(meta['universe'], contexts)}
        except READ_ERRORS:
            pass
    for item in state['assetPositions']:
        p = item['position']
        symbol, qty = p['coin'], number(p['szi'])
        if not qty or (not dex and ':' in symbol) or (dex and not symbol.startswith('io:')):
            continue
        # positionValue is the exchange's current notional for this exact position.
        value = p.get('positionValue')
        mark = marks.get(symbol)
        positions.append(_position(symbol, symbol.removeprefix('io:'), qty, mark,
                                   p.get('liquidationPx'), p.get('unrealizedPnl'), value))
    scope = (identity.deployment, user.lower())
    balances = None
    try:
        mode = read(url, dict(type='userAbstraction', user=user))
        if mode == 'unifiedAccount':
            scope = ('shared', user.lower())
            spot = read(url, dict(type='spotClearinghouseState', user=user))
            balances = _unified_balances(spot, url, read)
        elif mode == 'portfolioMargin':
            # Use the venue's portfolio valuation, not gross collateral before loans.
            scope = ('shared-portfolio', user.lower())
            portfolio = dict(read(url, dict(type='portfolio', user=user)))
            at, equity = portfolio['day']['accountValueHistory'][-1]
            if -5 <= time.time() - float(number(at)) / 1000 <= INTERVAL:
                balances = [('USD', number(equity))]
        elif mode in ('default', 'disabled', 'dexAbstraction'):
            balances = [('USDC', number(state['marginSummary']['accountValue']))]
    except READ_ERRORS:
        pass  # Balance coverage is independent of valid open positions.
    return positions, scope, balances


def _lighter(identity, read):
    url = DEPLOYMENTS[identity.deployment][0] + '/api/v1/'
    account = identity.account
    data = read(url + 'account?' + urlencode(dict(by='index', value=account, active_only='false')))
    if data['code'] != 200 or len(data['accounts']) != 1 or str(data['accounts'][0]['account_index']) != account:
        raise Reject('unexpected Lighter account')
    state = data['accounts'][0]
    opened = [p for p in state['positions'] if number(p['position'])]
    marks = {}
    if opened:
        try:
            books = read(url + 'orderBookDetails')
            if books['code'] == 200:
                marks = {(r['market_id'], r['symbol']): r.get('mark_price') for r in books['order_book_details']}
        except READ_ERRORS:
            pass
    positions = []
    for p in opened:
        if p['sign'] not in (-1, 1):
            raise Reject('unknown Lighter side')
        symbol = p['symbol']
        positions.append(_position(symbol, symbol, number(p['position'], True) * p['sign'],
                                   marks.get((p['market_id'], symbol)), p.get('liquidation_price'),
                                   p.get('unrealized_pnl'), p.get('position_value')))
    equity = state.get('total_asset_value')
    return positions, (identity.deployment, account), [('USDC', number(equity))] if equity is not None else None


def evedex_observation(identity, private, read):
    """Private returns only scoped fields from the read-only signer process."""
    snapshot = private(identity)
    positions = []
    markets = {}
    if snapshot['positions']:
        try:
            markets = {r['name']: r for r in read(DEPLOYMENTS[EVEDEX][0] + '/api/market/instrument')}
        except READ_ERRORS:
            pass
    for p in snapshot['positions']:
        symbol, qty = p['symbol'], number(p['quantity'])
        market = markets.get(symbol, {})
        mark = market.get('markPrice')
        unit = market.get('to', {}).get('symbol') == 'USD' and market.get('lotSize') == 1
        value = qty * number(mark) * number(market['multiplier'], True) if mark and unit else p.get('volume')
        group = market.get('from', {}).get('symbol') if unit else None
        positions.append(_position(symbol, group or symbol, qty, mark, None, p['pnl'], value))
    equity = snapshot['equity']
    return positions, (EVEDEX, identity.account), [('USDT', number(equity))] if equity is not None else None


def usdt_rates(read):
    response = read('https://api.kraken.com/0/public/Ticker?pair=USDCUSD,USDTUSD')
    if response['error']:
        raise Reject('FX quotes unavailable')
    quotes = response['result']
    usdt_usd = number(quotes['USDTZUSD']['c'][0], True)
    return {'USD': 1 / usdt_usd, 'USDC': number(quotes['USDCUSD']['c'][0], True) / usdt_usd, 'USDT': Decimal(1)}


class Portfolio:
    def __init__(self, root, accounts, private, read=_read):
        self.path = Path(root) / 'portfolio.sqlite3'
        self.accounts, self.private, self.read = accounts, private, read
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._sample, daemon=True, name='portfolio-balances')
        self.last = {}
        self.retries = {}
        self.cached = None
        self.identities = ()
        self.expires = 0

    def _sample(self):
        while not self.stop.is_set():
            try:
                with self.lock:
                    snapshot = self._refresh()
                    if not self.stop.is_set() and (snapshot['accounts'] or self.path.exists()):
                        self._record(snapshot)
            except Exception:
                logging.getLogger(__name__).warning('Portfolio snapshot unavailable')
            self.stop.wait(INTERVAL)

    def _record(self, snapshot):
        with closing(self._database()) as db, db:
            db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?)',
                       (int(snapshot['at']), snapshot['scope'], snapshot['total'] if snapshot['complete'] else None))
            db.execute('DELETE FROM snapshots WHERE at < ?', (time.time() - 31 * 86400,))

    def _database(self):
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE IF NOT EXISTS snapshots(at INTEGER PRIMARY KEY, scope TEXT NOT NULL, total TEXT)')
        return db

    def _observe(self, identity):
        try:
            if identity.deployment in HYPERCORE:
                return _hl(identity, self.read)
            if identity.deployment in LIGHTER:
                return _lighter(identity, self.read)
            if identity.deployment == EVEDEX:
                return evedex_observation(identity, self.private, self.read)
        except READ_ERRORS:
            pass
        return None

    def _refresh(self):
        accounts_by_market = {}
        for identity in self.accounts(None):
            account = identity.account.lower() if identity.deployment in HYPERCORE else identity.account
            accounts_by_market.setdefault((identity.deployment, account), identity)
        identities = tuple(accounts_by_market.values())
        if identities == self.identities and self.cached and time.monotonic() < self.expires:
            return self.cached
        at = time.time()
        accounts, positions, balances = [], [], {}
        uncovered = set()
        complete = bool(identities)
        self.last = {i: self.last[i] for i in identities if i in self.last}
        self.retries = {i: self.retries[i] for i in identities if i in self.retries}
        with ThreadPoolExecutor(max_workers=5) as pool:
            pending = {i: pool.submit(self._observe, i) for i in identities
                       if self.retries.get(i, (0, 0))[0] <= time.monotonic()}
            for identity in identities:
                result = pending[identity].result() if identity in pending else None
                stale = result is None
                complete &= not stale
                if not stale:
                    self.retries.pop(identity, None)
                    rows, scope, amounts = result
                    self.last[identity] = (at, rows)
                    if amounts is not None:
                        balances.setdefault(scope, amounts)
                    else:
                        uncovered.add(identity.deployment)
                        complete = False
                elif identity in pending:
                    delay = min(300, self.retries.get(identity, (0, 8))[1] * 2)
                    self.retries[identity] = time.monotonic() + delay, delay
                seen, rows = self.last.get(identity, (None, []))
                accounts.append(dict(venue=identity.deployment, stale=stale, at=seen))
                positions.extend(dict(p, venue=identity.deployment, stale=stale, at=seen) for p in rows)
        rates = {'USDT': Decimal(1)}
        if any(currency != 'USDT' and amount for values in balances.values() for currency, amount in values):
            try:
                rates = usdt_rates(self.read)
            except READ_ERRORS:
                pass
        totals = []
        fx_missing = False
        for values in balances.values():
            if any(amount and currency not in rates for currency, amount in values):
                fx_missing = True
                complete = False
                continue
            totals.append(exact_sum(amount * rates[currency] for currency, amount in values if amount))
        fingerprint = hashlib.sha256(json.dumps([sorted(accounts_by_market), sorted(balances)]).encode()).hexdigest()
        positions.sort(key=lambda p: (p['group'].casefold(), p['venue'], p['symbol'], p['side']))
        self.cached = dict(at=at, scope=fingerprint, positions=positions, accounts=accounts,
                           total=str(exact_sum(totals)) if totals else None, complete=complete,
                           missing_balances=sorted(uncovered), fx_missing=fx_missing)
        self.identities = identities
        self.expires = time.monotonic() + 14
        return self.cached

    def overview(self, days):
        if days not in (1, 7, 30):
            raise ValueError('invalid portfolio period')
        with self.lock:
            snapshot = self._refresh()
            history = []
            if self.path.is_file():
                with closing(self._database()) as db:
                    history = db.execute('SELECT at, scope, total FROM snapshots WHERE at >= ? ORDER BY at',
                                         (snapshot['at'] - days * 86400 - INTERVAL,)).fetchall()
            return dict(snapshot, history=history)
