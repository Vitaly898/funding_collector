"""Offline execution books: exact venue scope, sequence recovery and worker wake."""
from contextlib import closing
from decimal import Decimal
import json
from queue import Empty, Queue
from threading import Event
from types import SimpleNamespace
import time

import pytest

from funding_collector.domain import Reject
from funding_collector.live_markets import ASTER, ENT, EXT, HL, LIGHTER
from funding_collector.live_web_service import LiveService
from tests_fc.test_live_strategies import FillingSigner, snapshot, strategy
from tests_fc.test_live_web_service import wait_for
from tests_fc.test_supervised import KEYS, PASSWORD


def hl_book(symbol, at, bid='99', ask='100'):
    return dict(channel='l2Book', data=dict(coin=symbol, time=at, levels=[
        [dict(px=bid, sz='2'), dict(px='98', sz='.25')], [dict(px=ask, sz='1')]]))


def lighter_book(market, at, *, snapshot=True, begin=10, nonce=10, offset=10):
    return dict(type='subscribed/order_book' if snapshot else 'update/order_book',
                channel=f'order_book:{market}', timestamp=at,
                order_book=dict(code=0, nonce=nonce, begin_nonce=begin, offset=offset,
                                bids=[dict(price='102', size='3')], asks=[dict(price='103', size='1')]))


@pytest.mark.parametrize(('deployment', 'base', 'wire', 'url'), [
    (HL, 'kPEPE', 'kPEPE', 'wss://api.hyperliquid.xyz/ws'),
    (ENT, 'io:XAU', 'io:XAU', 'wss://api.hyperliquid.xyz/ws'),
    (ASTER, '1000PEPE', '1000PEPEUSDT', 'wss://fstream.asterdex.com/ws/1000pepeusdt@bookTicker'),
    (EXT, 'BTC', 'BTC-USD', 'wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/BTC-USD?depth=1'),
])
def test_snapshot_protocol_normalizes_exact_wire_scope_and_event_time(deployment, base, wire, url):
    from funding_collector.public_book_stream import protocol_for
    feed = protocol_for(deployment, base, 9)
    assert feed.url == url
    if deployment in (HL, ENT):
        assert feed.subscribe['subscription'] == dict(type='l2Book', coin=wire)
        frame = hl_book(wire, 100000)
        wrong_scope = hl_book(wire.lower(), 100000)
        old = hl_book(wire, 99999)
    elif deployment == ASTER:
        frame = dict(e='bookTicker', s=wire, E=100000, u=23, b='99', B='2', a='100', A='1')
        wrong_scope = dict(frame, s=base, u=24)
        old = dict(frame, u=22)
    else:
        data = dict(m=wire, b=[dict(p='99', q='2')], a=[dict(p='100', q='1')])
        frame = dict(type='SNAPSHOT', seq=3, ts=100000, data=data)
        wrong_scope = dict(frame, seq=4, data=dict(data, m=base))
        old = dict(frame, seq=5)
    book = feed.read(frame, now=101.25)
    assert book.observed_at == 100
    assert book.sides['bids'][0] == (Decimal('99'), Decimal('2'))
    with pytest.raises(Reject):
        feed.read(wrong_scope, now=101.25)
    with pytest.raises(Reject):
        feed.read(old, now=101.25)
    with pytest.raises(Reject):
        protocol_for(deployment, base, 9).read(frame, now=104)


@pytest.mark.parametrize('deployment', LIGHTER)
def test_lighter_delta_deletes_levels_and_gap_requires_new_snapshot(deployment):
    from funding_collector.public_book_stream import protocol_for
    feed = protocol_for(deployment, 'ETH', 17)
    assert ('mainnet.zklighter.elliot.ai' if LIGHTER[deployment] == 'core' else 'api.rh.lighter.xyz') in feed.url
    assert feed.subscribe == dict(type='subscribe', channel='order_book/17')
    feed.read(lighter_book(17, 100000), now=100)
    update = lighter_book(17, 100500, snapshot=False, nonce=12, offset=11)
    update['order_book']['bids'] = [dict(price='102', size='0'), dict(price='101.5', size='.01')]
    book = feed.read(update, now=101)
    assert book.observed_at == 100.5 and book.sides['bids'] == [(Decimal('101.5'), Decimal('.01'))]
    with pytest.raises(Reject):
        feed.read(lighter_book(17, 101000, snapshot=False, begin=11, nonce=13, offset=12), now=101)
    replacement = protocol_for(deployment, 'ETH', 17)
    with pytest.raises(Reject):
        replacement.read(update, now=101)
    assert replacement.read(lighter_book(17, 101000, nonce=2, offset=1), now=101)


class FakeSocket:
    def __init__(self):
        self.messages = Queue()
        self.sent = []
        self.closed = Event()

    def send(self, message):
        self.sent.append(json.loads(message))

    def recv(self):
        try:
            return json.dumps(self.messages.get(timeout=.05))
        except Empty:
            raise TimeoutError

    def close(self):
        self.closed.set()


def test_real_worker_wakes_on_ws_pair_only_after_fresh_signal_and_sends_one_maker(tmp_path):
    sockets = {}
    sent = []

    def connect(url):
        key = 'primary' if 'hyperliquid' in url else 'hedge'
        sockets[key] = FakeSocket()
        return sockets[key]

    class Signer(FillingSigner):
        async def submit(self, order):
            sent.append(order)
            ack = await super().submit(order)
            self.wake_event.set()
            return ack

    raw = dict(strategy('paired', 'ETH'), poll_seconds=60)
    market_id = raw['legs'][1]['asset_id']
    with closing(LiveService(tmp_path/'live', public_reader=snapshot, session_factory=Signer,
                             book_connector=connect)) as service:
        service.configure(raw)
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        assert not sockets
        service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')
        wait_for(lambda: len(sockets) == 2 and service.status()['state']['market_data']['fresh_until'])
        assert not sent
        first = sockets['hedge']
        stale = int((time.time()-10)*1000)
        first.messages.put(lighter_book(market_id, stale))
        wait_for(first.closed.is_set)
        wait_for(lambda: sockets['hedge'] is not first)
        hedge = service.status()['state']['market_data']['hedge']
        assert hedge['source'] == 'rest' and hedge['last_ws_error'] == 'invalid_event_time' and not sent
        now = int(time.time()*1000)
        sockets['primary'].messages.put(hl_book('ETH', now, bid='99.99', ask='100.01'))
        sockets['hedge'].messages.put(lighter_book(market_id, now))
        for i in range(1, 5):
            sockets['hedge'].messages.put(lighter_book(market_id, now, snapshot=False,
                begin=9+i, nonce=10+i, offset=10+i))
        wait_for(lambda: not service.status()['running'])
        assert [o.kind for o in sent] == ['LIMIT', 'MARKET']
        assert all(ws.closed.is_set() for ws in sockets.values())


def test_injected_reader_stays_rest_only(tmp_path, monkeypatch):
    from funding_collector import public_book_stream
    connections = []
    monkeypatch.setattr(public_book_stream, 'connect_socket', lambda url: connections.append(url))
    with closing(LiveService(tmp_path/'live', public_reader=snapshot, session_factory=FillingSigner)) as service:
        service.configure(strategy('offline', 'ETH'))
        for n, key in enumerate(KEYS):
            service.setup(n, key, PASSWORD)
        state = service.start([PASSWORD]*2, 'ARM EXACT SCOPED ORDERS')['state']
        pair = state['market_data']
        assert pair['fresh_until'] == min(pair[leg]['observed_at'] for leg in ('primary', 'hedge')) + 3
        assert all(pair[leg]['source'] == 'rest' and pair[leg]['ws_status'] == 'disabled'
                   for leg in ('primary', 'hedge'))
    assert not connections


def test_stale_rest_cannot_complete_pair_and_valid_fallback_wakes_without_a_poll():
    from funding_collector.public import PublicReadUnavailable
    from funding_collector.public_book_stream import PairedBookStream

    specs = [SimpleNamespace(symbol='ETH', asset_id=n, identity=SimpleNamespace(deployment=dep))
             for n, dep in enumerate((HL, 'rest-only'))]
    fresh_rest, wake = Event(), Event()
    socket = FakeSocket()
    def reader(spec):
        market, book, meta = snapshot(spec)
        if spec is specs[1] and not fresh_rest.is_set():
            book.observed_at -= 10
        return market, book, meta

    with PairedBookStream(specs, reader, wake, connector=lambda url: socket, poll_seconds=.5) as books:
        at = int(time.time()*1000) - 100
        socket.messages.put(hl_book('ETH', at))
        wait_for(lambda: books.projection()['primary']['source'] == 'ws')
        assert books.projection()['fresh_until'] is None
        with pytest.raises(PublicReadUnavailable):
            books.snapshots()
        wake.clear()
        fresh_rest.set()
        assert wake.wait(2)
        wait_for(lambda: books.projection()['fresh_until'] is not None)
        left, right = books.snapshots()
        assert left[1].observed_at == at/1000 < left[2]['received_at']
        assert [leg[2]['source'] for leg in (left, right)] == ['ws', 'rest']
        assert books.projection()['hedge']['ws_status'] == 'unsupported'
    assert socket.closed.is_set()


def test_shallow_bbo_uses_fresh_matching_rest_depth_without_inventing_ws_levels():
    from funding_collector.domain import Book
    from funding_collector.public_book_stream import PairedBookStream

    specs = [SimpleNamespace(symbol='ETH', asset_id=n, identity=SimpleNamespace(deployment=dep))
             for n, dep in enumerate(('rest-only', ASTER))]
    socket = FakeSocket()
    def reader(spec):
        market, _, meta = snapshot(spec)
        bids = [dict(price='100', remaining_base_amount='.25'), dict(price='99', remaining_base_amount='1')]
        asks = [dict(price='101', remaining_base_amount='2')]
        return market, Book(dict(bids=bids, asks=asks), time.time()), meta

    with PairedBookStream(specs, reader, Event(), connector=lambda url: socket, poll_seconds=.5,
                          hedge_depth=('bids', Decimal(1))) as books:
        frame = dict(e='bookTicker', s='ETHUSDT', E=int(time.time()*1000), u=1, b='100', B='.25', a='101', A='2')
        socket.messages.put(frame)
        wait_for(lambda: books.projection()['hedge']['ws_status'] == 'ready' and books.projection()['fresh_until'])
        sample = books.snapshots()[1]
        assert sample[2]['source'] == 'rest' and len(sample[1].sides['bids']) == 2
        # A newer, different best bid supersedes this REST depth immediately.
        socket.messages.put(dict(frame, u=2, b='98'))
        wait_for(lambda: books.projection()['hedge']['source'] == 'ws')
        sample = books.snapshots()[1]
        assert sample[1].sides['bids'] == [(Decimal(98), Decimal('.25'))]


def test_stopped_generation_cannot_publish_late_rest_or_block_shutdown():
    from funding_collector.public import PublicReadUnavailable
    from funding_collector.public_book_stream import PairedBookStream

    specs = [SimpleNamespace(symbol='ETH', asset_id=n, identity=SimpleNamespace(deployment='rest-only'))
             for n in range(2)]
    started, release, wake = Event(), Event(), Event()
    def reader(spec):
        started.set()
        assert release.wait(5)
        return snapshot(spec)

    books = PairedBookStream(specs, reader, wake, connector=lambda url: pytest.fail('unexpected socket'),
                             poll_seconds=60)
    try:
        with books:
            assert started.wait(1)
            before = time.monotonic()
        assert time.monotonic() - before < 2
    finally:
        release.set()
    for thread in books.threads:
        thread.join(timeout=1)
        assert not thread.is_alive()
    assert not wake.is_set() and books.projection()['fresh_until'] is None
    with pytest.raises(PublicReadUnavailable):
        books.snapshots()
