"""Worker-owned, credential-free execution books. Exchange events are hints, never orders."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
import json
import logging
import re
import threading
import time

from .domain import Book, Reject, number
from .live_markets import ASTER, ENT, EXT, HL, LIGHTER, MAX_AGE, PREVIEW_BOOK_AGE, public_symbol
from .public import PublicReadUnavailable


def _integer(value):
    if type(value) is not int or not 0 <= value <= 2**53-1:
        raise Reject('invalid public feed integer')
    return value


def _side(levels, price_key, size_key, *, delta=False):
    if not isinstance(levels, list) or len(levels) > 100_000:
        raise Reject('invalid public book levels')
    result = {}
    for level in levels:
        price = number(level[price_key], True)
        size = number(level[size_key], not delta)
        if size < 0 or price in result:
            raise Reject('invalid public book level')
        result[price] = size
    return result


class _Protocol:
    subscribe = None
    ping = None

    def __init__(self, symbol):
        self.symbol = symbol
        self.sequence = None
        self.timestamp = None

    def read(self, message, *, now):
        if not isinstance(message, dict) or message.get('error'):
            raise Reject('public stream error')
        result = self.levels(message)
        if result is None:
            return None
        event, bids, asks = result
        observed = _integer(event) / 1000
        if (not 0 <= now - observed <= PREVIEW_BOOK_AGE
                or self.timestamp is not None and event < self.timestamp):
            raise Reject('stale or regressing public event time')
        self.timestamp = event
        sides = {name: [dict(price=p, remaining_base_amount=q) for p, q in levels.items()]
                 for name, levels in [('bids', bids), ('asks', asks)]}
        book = Book(sides, observed)
        book.received_at = now
        return book


class _Hyperliquid(_Protocol):
    url = 'wss://api.hyperliquid.xyz/ws'
    ping = {'method': 'ping'}

    def __init__(self, symbol):
        super().__init__(symbol)
        self.subscribe = dict(method='subscribe', subscription=dict(type='l2Book', coin=symbol))

    def levels(self, message):
        if message.get('channel') != 'l2Book':
            return None
        data = message['data']
        if data['coin'] != self.symbol:
            raise Reject('public book coin mismatch')
        bids, asks = data['levels']
        return data['time'], _side(bids, 'px', 'sz'), _side(asks, 'px', 'sz')


class _Lighter(_Protocol):
    ping = {'type': 'ping'}

    def __init__(self, deployment, symbol, asset):
        super().__init__(symbol)
        host = 'mainnet.zklighter.elliot.ai' if LIGHTER[deployment] == 'core' else 'api.rh.lighter.xyz'
        self.url = f'wss://{host}/stream?readonly=true'
        self.subscribe = dict(type='subscribe', channel=f'order_book/{asset}')
        self.channel = f'order_book:{asset}'
        self.bids, self.asks = {}, {}
        self.offset = None

    def levels(self, message):
        kind = message.get('type')
        if kind not in ('subscribed/order_book', 'update/order_book'):
            return None
        data = message['order_book']
        if message['channel'] != self.channel or _integer(data['code']) != 0:
            raise Reject('Lighter book channel or status mismatch')
        nonce, offset = _integer(data['nonce']), _integer(data['offset'])
        if kind == 'subscribed/order_book':
            self.bids.clear()
            self.asks.clear()
        elif (self.sequence is None or _integer(data['begin_nonce']) != self.sequence
              or nonce < self.sequence or offset <= self.offset):
            raise Reject('Lighter book sequence gap')
        for key, levels in (('bids', self.bids), ('asks', self.asks)):
            for price, size in _side(data[key], 'price', 'size', delta=True).items():
                if size:
                    levels[price] = size
                else:
                    levels.pop(price, None)
            if len(levels) > 100_000:
                raise Reject('public book limit')
        self.sequence, self.offset = nonce, offset
        return message['timestamp'], self.bids, self.asks


class _Aster(_Protocol):
    def __init__(self, wire):
        super().__init__(wire)
        self.url = f'wss://fstream.asterdex.com/ws/{wire.lower()}@bookTicker'

    def levels(self, message):
        if message.get('e') != 'bookTicker':
            return None
        sequence = _integer(message['u'])
        if message['s'] != self.symbol or self.sequence is not None and sequence <= self.sequence:
            raise Reject('Aster book scope or sequence mismatch')
        self.sequence = sequence
        return message['E'], _side([message], 'b', 'B'), _side([message], 'a', 'A')


class _Extended(_Protocol):
    def __init__(self, wire):
        super().__init__(wire)
        self.url = f'wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/{wire}?depth=1'

    def levels(self, message):
        data = message.get('data')
        if data is None:
            return None
        sequence = _integer(message['seq'])
        if (message['type'] != 'SNAPSHOT' or data['m'] != self.symbol
                or self.sequence is not None and sequence != self.sequence + 1
                or len(data['b']) != 1 or len(data['a']) != 1):
            raise Reject('Extended book scope or snapshot sequence mismatch')
        self.sequence = sequence
        return message['ts'], _side(data['b'], 'p', 'q'), _side(data['a'], 'p', 'q')


def protocol_for(deployment, symbol, asset_id):
    """Canonical SessionSpec symbol -> exact public wire name, as in signer_factory."""
    if not isinstance(symbol, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}', symbol):
        raise Reject('invalid public book symbol')
    if deployment in (HL, ENT):
        if (deployment == ENT and not symbol.startswith('io:')) or (deployment == HL and ':' in symbol):
            raise Reject('public book namespace mismatch')
        return _Hyperliquid(symbol)
    if deployment in LIGHTER:
        return _Lighter(deployment, symbol, _integer(asset_id))
    if deployment == ASTER:
        return _Aster(public_symbol(deployment, symbol))
    if deployment == EXT:
        return _Extended(public_symbol(deployment, symbol))
    return None


def connect_socket(url):
    import websocket
    socket = websocket.create_connection(url, timeout=3, redirect_limit=0, suppress_origin=True)
    socket.settimeout(.5)
    return socket


@dataclass
class _Leg:
    spec: object
    ws_status: str
    last_ws_error: str | None = None
    ws: Book | None = None
    last_event: float = 0
    rest: tuple | None = None
    metadata_at: float = 0
    depth: tuple | None = None
    invalid_metadata: bool = False
    refresh_requested: threading.Event = field(default_factory=threading.Event)


def _fresh(book, now):
    return book is not None and 0 <= now - book.observed_at <= PREVIEW_BOOK_AGE


def _ws_error(error):
    # Never publish exception text, URLs, response headers, or frame contents.
    if isinstance(error, Reject):
        return {
            'Lighter book sequence gap': 'sequence_gap',
            'stale or regressing public event time': 'invalid_event_time',
            'regressing event after public stream reconnect': 'invalid_event_time',
            'Lighter book channel or status mismatch': 'channel_or_status_mismatch',
        }.get(str(error), 'invalid_book')
    if isinstance(error, TimeoutError):
        return 'book_silent' if error.args == ('public book silent',) else 'timeout'
    if getattr(error, 'status_code', None) == 429:
        return 'http_429'
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return 'invalid_message'
    return 'connection_error'


class PairedBookStream:
    """One subscriber and one REST refresh at most per leg; readers never mix generations.

    Each WS book borrows only its own adapter's scope-checked instrument. Dynamic
    Aster mark bounds expire with the REST observation. A missing/stale WS falls
    back to the original REST book, including its original timestamp.
    """
    def __init__(self, specs, reader, wake, *, connector, poll_seconds, hedge_depth=None):
        self.reader, self.wake, self.connector = reader, wake, connector
        self.refresh_interval = max(.5, min(2, poll_seconds))
        self.legs = [_Leg(spec, 'connecting' if connector else 'disabled') for spec in specs]
        self.legs[1].depth = hedge_depth
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.stopped = threading.Event()
        self.threads = []

    def __enter__(self):
        if self.connector:
            try:
                for leg in self.legs:
                    jobs = [self._refresh_loop]
                    if self._protocol(leg) is None:
                        leg.ws_status = 'unsupported'
                    else:
                        jobs.append(self._listen)
                    for job in jobs:
                        thread = threading.Thread(target=job, args=(leg,), daemon=True,
                                                  name=f'public-book-{job.__name__}')
                        thread.start()
                        self.threads.append(thread)
            except BaseException:
                self.close()
                raise
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self.lock:
            self.stopped.set()
            self.changed.notify_all()
            for leg in self.legs:
                leg.refresh_requested.set()
        # A blocking REST adapter or connection setup can outlive shutdown.
        # It holds no signer; stopped generations can neither publish nor wake.
        until = time.monotonic() + 1.5
        for thread in self.threads:
            thread.join(timeout=max(0, until - time.monotonic()))

    @staticmethod
    def _protocol(leg):
        spec = leg.spec
        return protocol_for(spec.identity.deployment, spec.symbol, spec.asset_id)

    def _listen(self, leg):
        from websocket import WebSocketTimeoutException
        delay = .5
        while not self.stopped.is_set():
            feed, socket = self._protocol(leg), None
            try:
                socket = self.connector(feed.url)
                if self.stopped.is_set():
                    return
                if feed.subscribe:
                    socket.send(json.dumps(feed.subscribe))
                last_book = last_ping = time.monotonic()
                while not self.stopped.is_set():
                    now = time.monotonic()
                    if now - last_book >= 15:
                        raise TimeoutError('public book silent')
                    if feed.ping and now - last_ping >= 30:
                        socket.send(json.dumps(feed.ping))
                        last_ping = now
                    try:
                        frame = socket.recv()
                    except (TimeoutError, WebSocketTimeoutException):
                        continue
                    received_at = time.time()
                    if not frame or len(frame) > 4 * 1024 * 1024:
                        raise Reject('invalid public frame length')
                    message = json.loads(frame, parse_float=Decimal)
                    if isinstance(feed, _Lighter) and message.get('type') == 'ping':
                        socket.send('{"type":"pong"}')
                        continue
                    book = feed.read(message, now=received_at)
                    if book is not None:
                        with self.lock:
                            if self.stopped.is_set():
                                return
                            if book.observed_at < leg.last_event:
                                raise Reject('regressing event after public stream reconnect')
                            leg.last_event = book.observed_at
                            leg.ws, leg.ws_status = book, 'ready'
                            self.changed.notify_all()
                            self.wake.set()
                        last_book = time.monotonic()
                        delay = .5
            except Exception as error:
                with self.lock:
                    if not self.stopped.is_set():
                        reason = _ws_error(error)
                        changed = leg.ws_status != 'reconnecting' or reason != leg.last_ws_error
                        leg.last_ws_error = reason
                        leg.ws, leg.ws_status = None, 'reconnecting'
                        if changed:
                            leg.refresh_requested.set()
                            self.wake.set()
                            logging.getLogger('funding_collector.execution').info(json.dumps(dict(
                                event='public_book_reconnecting', deployment=leg.spec.identity.deployment,
                                market=leg.spec.symbol, reason_code=reason)))
            finally:
                if socket is not None:
                    try:
                        socket.close()
                    except Exception:
                        pass
            self.stopped.wait(delay)
            delay = min(30, 2 * delay)

    @staticmethod
    def _metadata_expiry(leg):
        age_limit = PREVIEW_BOOK_AGE if leg.spec.identity.deployment == ASTER else MAX_AGE
        return leg.metadata_at + age_limit

    @staticmethod
    def _needs_depth(leg):
        if leg.depth is None or leg.ws is None:
            return False
        side, step = leg.depth
        levels = leg.ws.sides[side]
        return len(levels) == 1 and levels[0][1] < step

    def _select(self, leg, now):
        if self.stopped.is_set():
            raise PublicReadUnavailable('public book stream stopped')
        if leg.invalid_metadata:
            raise Reject('invalid public adapter snapshot')
        if (_fresh(leg.ws, now) and leg.rest is not None
                and leg.metadata_at <= now <= self._metadata_expiry(leg)):
            # A depth=1 feed may not cover the configured step. Use a whole
            # fresh REST book only when its BBO still matches the live signal.
            # Never splice older REST levels under a newer WS price.
            rest_book = leg.rest[1]
            if (self._needs_depth(leg) and _fresh(rest_book, now)
                    and len(rest_book.sides[leg.depth[0]]) > 1
                    and all(rest_book.sides[key][0] == leg.ws.sides[key][0] for key in ('bids', 'asks'))):
                return leg.rest
            return (leg.rest[0], leg.ws, dict(source='ws', received_at=leg.ws.received_at,
                    book_observed_at_unix_s=leg.ws.observed_at))
        if leg.rest is not None and _fresh(leg.rest[1], now):
            return leg.rest
        raise PublicReadUnavailable('no fresh public book')

    def _refresh(self, leg):
        if self.stopped.is_set():
            raise PublicReadUnavailable('public book stream stopped')
        sample = self.reader(leg.spec)
        market, book, metadata = sample
        if (market.symbol, market.market_id) != (leg.spec.symbol, leg.spec.asset_id):
            raise Reject('REST instrument scope changed')
        received = time.time()
        sample = market, book, dict(metadata, source='rest', received_at=received)
        with self.lock:
            if self.stopped.is_set():
                raise PublicReadUnavailable('public book stream stopped')
            leg.rest, leg.metadata_at, leg.invalid_metadata = sample, min(received, book.observed_at), False
            if self.connector:
                self.changed.notify_all()
                self.wake.set()
        return sample

    def _refresh_loop(self, leg):
        delay = self.refresh_interval
        last_error = None
        while not self.stopped.is_set():
            with self.lock:
                if self.stopped.is_set():
                    return
                leg.refresh_requested.clear()
                now = time.time()
                needed = (not _fresh(leg.ws, now) or leg.rest is None or self._needs_depth(leg)
                          or self._metadata_expiry(leg) < now + self.refresh_interval)
            if needed:
                try:
                    self._refresh(leg)
                    if last_error is not None:
                        logging.getLogger('funding_collector.execution').info(json.dumps(dict(
                            event='public_book_rest_recovered', deployment=leg.spec.identity.deployment,
                            market=leg.spec.symbol, reason_code=last_error)))
                        last_error = None
                    delay = self.refresh_interval
                except Exception as error:
                    with self.lock:
                        if self.stopped.is_set():
                            return
                        if not isinstance(error, (PublicReadUnavailable, OSError)):
                            leg.rest, leg.invalid_metadata = None, True
                        self.changed.notify_all()
                        self.wake.set()
                    delay = min(30, 2 * delay)
                    reason = 'transport_unavailable' if isinstance(error, (PublicReadUnavailable, OSError)) else 'invalid_snapshot'
                    if reason != last_error:
                        logging.getLogger('funding_collector.execution').warning(json.dumps(dict(
                            event='public_book_rest_failed', deployment=leg.spec.identity.deployment,
                            market=leg.spec.symbol, reason_code=reason, retry_in_seconds=delay)))
                        last_error = reason
                    self.stopped.wait(delay)
                    continue
            leg.refresh_requested.wait(delay)

    def snapshots(self):
        if not self.connector:
            # Preserve the explicit reader seam and parallel REST reads.
            with ThreadPoolExecutor(max_workers=2) as pool:
                tuple(pool.map(self._refresh, self.legs))
        with self.lock:
            now = time.time()
            return tuple(self._select(leg, now) for leg in self.legs)

    def snapshot(self, index):
        leg = self.legs[index]
        if not self.connector:
            self._refresh(leg)
        deadline = time.monotonic() + .5
        with self.lock:
            while True:
                try:
                    return self._select(leg, time.time())
                except PublicReadUnavailable:
                    remaining = deadline - time.monotonic()
                    if not self.connector or index == 0 or self.stopped.is_set() or remaining <= 0:
                        raise
                    # Do not queue another blocking REST read in front of a
                    # cancel/deadline. The hedge has its own refresh thread.
                    leg.refresh_requested.set()
                    self.changed.wait(remaining)

    def projection(self):
        with self.lock:
            now = time.time()
            result = {}
            for name, leg in zip(('primary', 'hedge'), self.legs):
                try:
                    _, book, metadata = self._select(leg, now)
                    at, source = book.observed_at, metadata['source']
                    expires = at + PREVIEW_BOOK_AGE
                    if source == 'ws':
                        expires = min(expires, self._metadata_expiry(leg))
                except Reject:
                    source, at, expires = 'unavailable', None, None
                status = leg.ws_status
                if status == 'ready' and not _fresh(leg.ws, now):
                    status = 'stale'
                result[name] = dict(source=source, observed_at=at, ws_status=status, fresh_until=expires)
                if leg.last_ws_error:
                    result[name]['last_ws_error'] = leg.last_ws_error
            expiries = [row['fresh_until'] for row in result.values()]
            result['fresh_until'] = min(expiries) if None not in expiries else None
            return result
